# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Hegemony worker: executes flow steps as Temporal activities.

Steps themselves live in out-of-tree plugin wheels; this package hosts them,
supplies the services they call, and reports results back to the API.
"""
