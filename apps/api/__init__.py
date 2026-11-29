# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Hegemony HTTP API: FastAPI routers, schemas, and the services behind them.

Runs the request/response half of the platform. Long-running work is handed to
Temporal and executed by ``apps.worker``; this package never blocks on it.
"""
