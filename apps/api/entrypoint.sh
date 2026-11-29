#!/bin/bash

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# API entrypoint script

set -e

cd /app

echo "Starting API server..."

# Use the Python entrypoint for port binding
exec python -m apps.api.run
