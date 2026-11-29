# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The NFLOG stream reader: per-destination denial detail for one step.

The stream format under test is not invented — the fixture lines are the
shape ulogd 2.0.8's JSON output actually writes (captured off a live
pipeline), because this reader's whole job is parsing a foreign program's
output and a made-up fixture would test agreement with itself.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from apps.worker.egress_nflog import (
    format_denied_destinations,
    read_step_denied_destinations,
)

_PREFIX = "8bc8f691:02:42:ac:1f:00:5a"
_OTHER_PREFIX = "8bc8f691:02:42:ac:1f:00:5b"


def _line(
    *,
    prefix: str = _PREFIX,
    dest: str = "192.0.2.99",
    port: int = 4443,
    proto: int = 6,
    sec: int = 1_786_700_000,
) -> str:
    # Field set and names exactly as ulogd's JSON output emits them.
    return json.dumps(
        {
            "timestamp": "2026-08-14T09:48:54.759474",
            "dvc": "Netfilter",
            "raw.pktlen": 40,
            "raw.pktcount": 1,
            "oob.prefix": prefix,
            "oob.time.sec": sec,
            "oob.time.usec": 759474,
            "oob.mark": 0,
            "oob.ifindex_in": 2,
            "oob.ifindex_out": 4,
            "oob.hook": 2,
            "ip.protocol": proto,
            "src_port": 4444,
            "dest_port": port,
            "src_ip": "10.213.0.7",
            "dest_ip": dest,
        }
    )


@pytest.fixture
def stream(tmp_path, monkeypatch):
    path = tmp_path / "nflog.json"

    def configure(*lines: str) -> None:
        path.write_text("\n".join(lines) + "\n")

    monkeypatch.setattr(
        "apps.worker.egress_nflog.get_settings",
        lambda: SimpleNamespace(container_egress_nflog_file=str(path)),
    )
    return configure


def test_aggregates_this_step_s_denials(stream) -> None:
    stream(
        _line(),
        _line(),
        _line(dest="192.0.2.7", port=53, proto=17),
    )
    denied = read_step_denied_destinations(_PREFIX, 1_786_600_000)
    assert denied == [
        {"destination": "192.0.2.99", "port": 4443, "proto": "tcp", "packets": 2},
        {"destination": "192.0.2.7", "port": 53, "proto": "udp", "packets": 1},
    ]


def test_other_steps_lines_are_invisible(stream) -> None:
    """The prefix is the whole attribution story — a sibling iteration's
    denials must not leak into this step's report."""
    stream(_line(prefix=_OTHER_PREFIX), _line())
    denied = read_step_denied_destinations(_PREFIX, 0)
    assert denied is not None
    assert [d["packets"] for d in denied] == [1]


def test_lines_before_this_launch_are_invisible(stream) -> None:
    """An activity retry reuses the MAC; yesterday's lines must not resurface."""
    stream(_line(sec=1_786_600_000), _line(sec=1_786_700_500))
    denied = read_step_denied_destinations(_PREFIX, 1_786_700_000)
    assert denied is not None
    assert sum(d["packets"] for d in denied) == 1


def test_a_torn_line_is_skipped_not_fatal(stream) -> None:
    """The sidecar writes while the worker reads; a mid-write tail is normal."""
    stream('{"oob.prefix": "8bc8f691:02:42', _line())
    denied = read_step_denied_destinations(_PREFIX, 0)
    assert denied is not None
    assert sum(d["packets"] for d in denied) == 1


def test_no_stream_configured_reads_as_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(
        "apps.worker.egress_nflog.get_settings",
        lambda: SimpleNamespace(container_egress_nflog_file=""),
    )
    assert read_step_denied_destinations(_PREFIX, 0) is None


def test_a_missing_file_reads_as_unavailable(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "apps.worker.egress_nflog.get_settings",
        lambda: SimpleNamespace(container_egress_nflog_file=str(tmp_path / "absent.json")),
    )
    assert read_step_denied_destinations(_PREFIX, 0) is None


def test_a_configured_stream_with_no_samples_reads_as_empty(stream) -> None:
    """Distinct from unavailable: 'nothing was sampled' is a real answer and
    the report may say so, where 'no stream' must stay silent."""
    stream(_line(prefix=_OTHER_PREFIX))
    assert read_step_denied_destinations(_PREFIX, 0) == []


def test_the_destination_list_is_capped(stream) -> None:
    stream(*[_line(dest=f"192.0.2.{i}") for i in range(1, 40)])
    denied = read_step_denied_destinations(_PREFIX, 0)
    assert denied is not None
    assert len(denied) == 20


def test_prose_renders_destination_port_proto_and_count() -> None:
    prose = format_denied_destinations(
        [
            {"destination": "192.0.2.99", "port": 4443, "proto": "tcp", "packets": 3},
            {"destination": "192.0.2.7", "port": 0, "proto": "icmp", "packets": 1},
        ]
    )
    assert prose == "192.0.2.99:4443/tcp x3, 192.0.2.7/icmp x1"
