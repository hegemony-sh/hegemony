# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Framework-agnostic target-resolution payload contracts."""

from typing import TypeAlias, TypedDict


class StepTargetResolution(TypedDict):
    """Resolved per-step targeting payload sent from API to worker."""

    ips: list[str]


StepTargetsResolvedByNode: TypeAlias = dict[str, StepTargetResolution]
