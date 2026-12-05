# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Write the readable seed inputs of every fuzz target into a corpus root.

The seeds are realistic inputs and the edge cases each target refuses. They
start every campaign, and replaying them is the regression test pull
requests run (``task fuzz:replay``), so a seed must never fail its oracle.
Each file is named by the SHA-256 of its bytes, so writing the seeds again
over a corpus adds nothing twice. Stdlib only: the ClusterFuzzLite build
runs it before anything is installed.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path

#: The YAML tab's preview of a three-node flow, as ``build_flow_yaml_preview``
#: writes it. The flow YAML harness edits against it.
FLOW_PREVIEW = """\
schema_version: 3
flows:
  - name: Edge check
    description: Checks the edge
    tags:
      team: netops
    definition:
      graph:
        edges:
          - source: check:success
            target: done
          - source: start:start
            target: check
        nodes:
          - handler: probe.connectivity
            id: check
            name: Check BGP
            params:
              timeout: '{{ vars.timeout }}'
            position_x: 300
          - id: done
            name: Done
            position_x: 600
            terminal_status: success
            type: terminal
          - id: start
            name: Start
            type: start
flow_defaults:
  node:
    type: step
    tags: {}
    handler: null
    policy: null
    mounted_files: null
    trigger_limit: null
    join_mode: null
    failure_policy: null
    cancel_policy: null
    branch_mode: null
    cases: null
    value_expr: null
    loop_mode: null
    condition: null
    count: null
    items_expr: null
    max_iterations: null
    iteration_delay_sec: null
    collect: null
    on_body_failure: null
    max_parallel_iterations: null
    parallel_failure_policy: null
    loop_ref: null
    assignments: null
    terminal_status: null
    scope_id: null
    position_x: 0
    position_y: 0
    port_anchors: null
    target_selectors: []
    params: {}
    config: {}
  edge:
    type: execution
    label: null
    label_offset: null
    waypoints: null
  interface_node:
    parent_id: null
    width: null
    height: null
    position_x: 0
    position_y: 0
  interface_node_data:
    label: null
    description: null
    field_id: null
    field_type: null
    required: false
    default_value: null
    config: {}
    runtime_layout: null
    collapsible: false
  interface_edge:
    relations: []
    label: null
"""

_OCI_INDEX = "application/vnd.oci.image.index.v1+json"
_OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"


def _json(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()


def _tar(members: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, body in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            info.mtime = 0
            tar.addfile(info, io.BytesIO(body))
    return out.getvalue()


def _descriptor(media_type: str, body: bytes, **extra: object) -> tuple[dict, str]:
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    return {"mediaType": media_type, "digest": digest, "size": len(body), **extra}, (
        "blobs/sha256/" + digest.split(":", 1)[1]
    )


def _image(members: dict[str, bytes], arch: str) -> dict:
    """Add one single-platform image's blobs to ``members``; return its manifest descriptor."""
    config = _json({"architecture": arch, "os": "linux", "rootfs": {"type": "layers"}})
    layer = _tar({"etc/hostname": arch.encode()})
    config_descriptor, config_path = _descriptor("application/vnd.oci.image.config.v1+json", config)
    layer_descriptor, layer_path = _descriptor("application/vnd.oci.image.layer.v1.tar", layer)
    manifest = _json(
        {
            "schemaVersion": 2,
            "mediaType": _OCI_MANIFEST,
            "config": config_descriptor,
            "layers": [layer_descriptor],
        }
    )
    descriptor, path = _descriptor(
        _OCI_MANIFEST, manifest, platform={"os": "linux", "architecture": arch}
    )
    members.update({config_path: config, layer_path: layer, path: manifest})
    return descriptor


def _oci_archives() -> list[bytes]:
    layout = b'{"imageLayoutVersion":"1.0.0"}'
    # One image, as `skopeo copy ... oci-archive:` writes it.
    single: dict[str, bytes] = {"oci-layout": layout}
    image = _image(single, "amd64")
    image["annotations"] = {"org.opencontainers.image.ref.name": "latest"}
    single["index.json"] = _json({"schemaVersion": 2, "manifests": [image]})
    # A multi-platform index of which the archive holds one platform, as
    # `docker save` with the containerd store writes it.
    partial: dict[str, bytes] = {"oci-layout": layout}
    amd64 = _image(partial, "amd64")
    arm64 = _image({}, "arm64")
    index = _json({"schemaVersion": 2, "mediaType": _OCI_INDEX, "manifests": [amd64, arm64]})
    index_descriptor, index_path = _descriptor(
        _OCI_INDEX,
        index,
        annotations={"io.containerd.image.name": "registry.example/library/alpine:latest"},
    )
    partial[index_path] = index
    partial["index.json"] = _json({"schemaVersion": 2, "manifests": [index_descriptor]})
    two_images = dict(single)
    second = _image(two_images, "arm64")
    second["annotations"] = {"org.opencontainers.image.ref.name": "3.20"}
    two_images["index.json"] = _json({"schemaVersion": 2, "manifests": [image, second]})
    valid = _tar(single)
    return [
        valid,
        _tar({"./" + name: body for name, body in partial.items()}),
        _tar(two_images),
        # A `docker save` archive from before Docker 25, without an OCI index.
        _tar({"manifest.json": b'[{"Config":"c.json","Layers":[]}]', "c.json": b"{}"}),
        _tar({**single, "oci-layout": b'{"imageLayoutVersion":"2.0.0"}'}),
        _tar({**single, "index.json": b'{"schemaVersion":2,"manifests":[]}'}),
        gzip.compress(valid, mtime=0),
        valid[: len(valid) // 2],
        b"",
        b"not a tar archive",
    ]


SEEDS: dict[str, list[bytes]] = {
    "sandbox_template_fuzzer": [
        s.encode()
        for s in [
            "Hello {{ name }}",
            "{{ name | upper }} has {{ items | length }} items",
            "{% for item in items %}{{ loop.index }}={{ item }};{% endfor %}",
            "{% if n > 5 %}{{ n * 2 }}{% else %}{{ n ** 2 }}{% endif %}",
            "{{ 'x' * 10 }}{{ [1, 2] * 3 }}{{ 'a' ~ name ~ 'b' }}",
            "{{ '%s-%05d' % (name, n) }}{{ '{:>10}'.format(name) }}",
            "{{ text.expandtabs(4) }}{{ name.center(20) }}{{ name.replace('-', '_') }}",
            "{{ items | join(', ') }}{{ text | indent(2) }}{{ name | center(30) }}",
            "{{ items | batch(2) | list }}{{ items | slice(2) | list }}",
            "{{ name | regex_replace('-(\\\\d+)$', '_\\\\1') }}{{ name | regex_search('sw') }}",
            "{{ 'yes' | bool }}{{ name | quote }}{{ n is odd | ternary('odd', 'even') }}",
            "{{ mapping | dictsort }}{{ mapping.c.d }}{{ markup }}{{ blob }}",
            "{{ canary.public }}{{ canary.method() }}",
            "{{ canary._private }}{{ name.__class__ }}{{ cycler.__init__.__globals__ }}",
            "{{ 'x' * 99999999 }}",
            "{{ 9 ** 99999 }}",
            "{{ '%099999999d' % 1 }}",
            "{{ '{:99999999}'.format(1) }}",
            "{{ name.ljust(99999999) }}",
            "{{ ('\\t' * 1000).expandtabs(99999) }}",
            "{{ range(99999) | join('x' * 1000) }}",
            "{{ 1 / 0 }}",
            "{{ undefined_name }}",
            "{{ range(99e991, 40) }}{{ [1e999, -1e999, 1e999 - 1e999] | first }}{{ [1e999][n - 7] }}",
            "{% for %}",
            "n > 5 and name.startswith('core')",
        ]
    ],
    "oci_archive_fuzzer": [b"\x00" + archive for archive in _oci_archives()]
    + [b"\xff" + bytes(range(256)), b"\xff" + b"\x01" * 64, b"\xff"],
    "yaml_bounded_fuzzer": [
        s.encode()
        for s in [
            "name: edge\ndescription: Checks the edge\ntags:\n  team: netops\n",
            "schema_version: 3\nflows:\n  - name: a\n    definition: {graph: {nodes: [], edges: []}}\n",
            "a: &a [x, y]\nb: *a\nc: {<<: {k: v}, d: 1}\n",
            "a0: &a0 [x, x, x, x, x, x, x, x, x, x]\n"
            + "".join(f"a{i}: &a{i} [{', '.join([f'*a{i - 1}'] * 10)}]\n" for i in range(1, 9)),
            "&a [*a]\n",
            "[" * 5000 + "]" * 5000,
            "!!binary aGVsbG8=\n",
            # An explicit date tag on text that matches no date pattern.
            "d: !!timestamp abc\n",
            # Safe tags whose values are lists of tuples.
            "!!omap [{a: 1}, {b: 2}]\n",
            "!!pairs [{a: 1}, {a: 2}]\n",
            "!!python/object/apply:os.system ['true']\n",
            "a: 1\na: 2\n",
            "--- 1\n--- 2\n",
            "﻿key: value\n",
            "",
        ]
    ],
    "flow_yaml_fuzzer": [
        s.encode()
        for s in [
            FLOW_PREVIEW,
            FLOW_PREVIEW.replace("name: Edge check", "name: Core check"),
            FLOW_PREVIEW.replace("    tags:\n      team: netops\n", ""),
            FLOW_PREVIEW.replace("position_x: 600", "position_x: 600\n            bogus: 1"),
            FLOW_PREVIEW.replace("schema_version: 3", "schema_version: 2"),
            FLOW_PREVIEW.replace("team: netops", "team: &t netops\n      owner: *t"),
            FLOW_PREVIEW.replace("timeout: '{{ vars.timeout }}'", "timeout: !!binary aGk="),
            FLOW_PREVIEW.replace("timeout: '{{ vars.timeout }}'", "timeout: .inf"),
            FLOW_PREVIEW + "flows: []\n",
            "flows: []\n",
            "- just\n- a list\n",
            "a: [\n",
            "",
        ]
    ],
    "regex_safety_fuzzer": [
        s.encode()
        for s in [
            "^[a-z][a-z0-9-]{0,62}$\ncore-sw-01",
            "^\\d{1,3}(\\.\\d{1,3}){3}$\n10.0.0.1",
            "^(ge|xe|et)-\\d+/\\d+/\\d+$\nge-0/0/1",
            "^[A-Z]{3}-\\d{4}$\nABC-1234",
            "(a+)+$\naaaaaaaaaaaaaaaaaaaaaaaaaaaaa!",
            "(a|aa)*$\naaaaaaaaaaaaaaaaaaaaaaaaaaaaa!",
            "(\\w+\\s?)*$\nhello world hello world hello!",
            "(?<=a)b\nab",
            "(a)\\1\naa",
            "[\nx",
        ]
    ],
    "egress_rule_fuzzer": [
        s.encode()
        for s in [
            "10.0.1.5:443/tcp\n10.0.0.0/16:443/tcp",
            "10.0.1.0/24:80-90\n10.0.0.0/8:1-1000",
            "10.0.1.5\n10.0.0.0/8",
            "10.0.1.5:53/udp\n10.0.0.0/8/udp",
            "10.0.1.5/tcp\n10.0.0.0/8:1-65535/tcp",
            "[2001:db8::1]:443/tcp\n[2001:db8::/32]:443",
            "[::ffff:10.0.0.1]\n10.0.0.0/8",
            # ipaddress writes this back as [::ffff:0.16.0.1]:446.
            "[::ffff:10:1]:446\n[::ffff:0:0/96]:1-1000",
            "api.example.com:443\napi.example.com:443",
            "0.0.0.0/0\n0.0.0.0/0:1-65535",
            "10.0.0.1:0\n10.0.0.1:65536\n10.0.0.1:90-80",
            "999.0.0.1\n[zz::1]\n",
        ]
    ],
    "path_safety_fuzzer": [
        s.encode()
        for s in [
            "flows/edge/flow.yaml",
            "./flows//edge/./flow.yaml",
            "flows/edge/",
            "../etc/passwd",
            "flows/../../etc/passwd",
            "/etc/passwd",
            "flows\\..\\secret",
            "flows/\x00/flow.yaml",
            " flows/edge ",
            "flows/ ../edge",
            ".",
            "",
            "a/" * 2000,
        ]
    ],
}


def seed_corpus(root: Path) -> None:
    """Write every target's seeds under ``root/<target>/``."""
    for name, seeds in SEEDS.items():
        directory = root / name
        directory.mkdir(parents=True, exist_ok=True)
        for data in seeds:
            (directory / hashlib.sha256(data).hexdigest()).write_bytes(data)


if __name__ == "__main__":
    seed_corpus(Path(sys.argv[1]))
