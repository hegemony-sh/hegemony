# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The host's side of the cross-repository release train.

The plugin repositories release on their own; this repository pins one released
revision of each (``.github/plugin-pins.json``), gates its own release on those
pins being released tags, publishes what it was built with as the
``hegemony-release.json`` release asset, and tells the demo repository about the
new version. ``docs/development/release-process.md`` describes the train;
:mod:`scripts.release.pins` holds what the two entrypoints share.
"""
