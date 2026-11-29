# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Local inventory provider config schema."""

from pydantic import BaseModel, ConfigDict


class LocalProviderConfig(BaseModel):
    """Configuration for the local provider, which needs none."""

    model_config = ConfigDict(extra="forbid")
