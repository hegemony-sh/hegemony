# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared default values for domain models.

Single source of truth for field defaults that are otherwise repeated across the
ORM model, the request/response schemas, and the inventory import schema. Keeping
them here lets the OpenAPI spec (and the generated UI defaults) stay in lockstep
with the backend without re-declaring the same literal in several files.

This module MUST NOT import FastAPI, Temporal, SQLAlchemy, or any framework.
"""

from packages.core.enums import WebhookAuthMode

# Device defaults
DEFAULT_DEVICE_PLATFORM = "ios-xe"
DEFAULT_DEVICE_MGMT_PORT = 22

# Git repository defaults
DEFAULT_GIT_REPOSITORY_BRANCH = "main"
DEFAULT_GIT_REPOSITORY_SYNC_STALE_SECONDS = 300

# Schedule defaults
DEFAULT_SCHEDULE_TIMEZONE = "UTC"
DEFAULT_SCHEDULE_ENABLED = True

# Notification defaults
DEFAULT_NOTIFICATION_DESTINATION_ENABLED = True
DEFAULT_FLOW_NOTIFICATION_SUBSCRIPTION_ENABLED = True

# Webhook defaults
DEFAULT_WEBHOOK_AUTH_MODE = WebhookAuthMode.HMAC_SHA256
DEFAULT_WEBHOOK_REPLAY_WINDOW_SECONDS = 300
DEFAULT_WEBHOOK_RATE_LIMIT_PER_MINUTE = 60
DEFAULT_WEBHOOK_ENABLED = True

# Platform sync profile defaults
DEFAULT_PLATFORM_SYNC_PROFILE_ENABLED = False
DEFAULT_PLATFORM_SYNC_PROFILE_SCHEDULE_ENABLED = False
