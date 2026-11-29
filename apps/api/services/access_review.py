# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The access review export.

One document of every user, the organizations and roles they hold, when they
last signed in, and the personal access tokens issued to them, for a periodic
review of who can do what. Platform roles are not here: they live in Keycloak
(or the identity provider behind it), and the API never reads them for anyone
but the caller.

A token belongs to a username rather than to a user row, so it is listed under
every user with that username, and under ``tokens_without_user`` when no user
has it.
"""

from __future__ import annotations

import csv
import io
from collections import defaultdict
from datetime import UTC, datetime
from typing import Literal, cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Organization, OrgMembership, PersonalAccessToken, User
from ..schemas import (
    AccessReviewExport,
    AccessReviewMembership,
    AccessReviewToken,
    AccessReviewTokenStatus,
    AccessReviewUser,
    OrgRole,
    PATScope,
)

#: Columns of the CSV form, one row per organization role or token.
CSV_COLUMNS = (
    "username",
    "sub",
    "email",
    "user_active",
    "last_login_at",
    "access",
    "organization",
    "role_or_scopes",
    "source",
    "token_name",
    "token_prefix",
    "token_status",
    "granted_at",
    "expires_at",
    "last_used_at",
    "issued_by",
)

# A spreadsheet runs a cell that starts with one of these as a formula. Names,
# emails and token names are chosen by users, so such a cell is written as text.
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _utc(value: datetime | None) -> datetime | None:
    # SQLite hands back naive datetimes; they are UTC.
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def token_status(token: PersonalAccessToken, now: datetime) -> AccessReviewTokenStatus:
    """Revoked, then expired, then active: the order the API refuses a token in."""
    if token.revoked_at is not None:
        return "revoked"
    expires_at = _utc(token.expires_at)
    if expires_at is not None and expires_at <= now:
        return "expired"
    return "active"


async def build(db: AsyncSession, *, include_revoked: bool, now: datetime) -> AccessReviewExport:
    """Collect every user, membership and token into one export.

    Each membership and token is read with its organization in one query: under
    READ COMMITTED a separate query for the organizations could miss one
    committed between the two.
    """
    memberships: dict[UUID, list[AccessReviewMembership]] = defaultdict(list)
    membership_rows = await db.execute(
        select(OrgMembership, Organization).join(
            Organization, Organization.id == OrgMembership.org_id
        )
    )
    for membership, org in membership_rows.tuples():
        memberships[membership.user_id].append(
            AccessReviewMembership(
                org_id=org.id,
                org_slug=org.slug,
                org_name=org.name,
                org_active=org.is_active,
                role=cast(OrgRole, membership.role),
                source=cast(Literal["manual", "idp"], membership.source),
                granted_at=membership.created_at,
            )
        )

    query = (
        select(PersonalAccessToken, Organization)
        .outerjoin(Organization, Organization.id == PersonalAccessToken.org_id)
        .order_by(PersonalAccessToken.created_at)
    )
    if not include_revoked:
        query = query.where(PersonalAccessToken.revoked_at.is_(None))
    tokens: dict[str, list[AccessReviewToken]] = defaultdict(list)
    for token, org in (await db.execute(query)).tuples():
        tokens[token.user_username].append(
            AccessReviewToken(
                id=token.id,
                owner_username=token.user_username,
                name=token.name,
                display_prefix=token.display_prefix,
                org_id=token.org_id,
                org_slug=org.slug if org is not None else None,
                scopes=[cast(PATScope, scope) for scope in token.scopes],
                status=token_status(token, now),
                created_at=token.created_at,
                expires_at=token.expires_at,
                last_used_at=token.last_used_at,
                revoked_at=token.revoked_at,
                issued_by_username=token.issued_by_username,
            )
        )

    users = []
    usernames = set()
    for user in (await db.execute(select(User).order_by(User.username, User.sub))).scalars():
        usernames.add(user.username)
        users.append(
            AccessReviewUser(
                id=user.id,
                sub=user.sub,
                username=user.username,
                email=user.email,
                display_name=user.display_name,
                is_active=user.is_active,
                created_at=user.created_at,
                last_login_at=user.last_login_at,
                memberships=sorted(memberships[user.id], key=lambda item: item.org_slug),
                tokens=tokens.get(user.username, []),
            )
        )

    return AccessReviewExport(
        generated_at=now,
        include_revoked=include_revoked,
        users=users,
        tokens_without_user=[
            token for username in sorted(set(tokens) - usernames) for token in tokens[username]
        ],
    )


def _cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()
    text = str(value)
    if text.startswith(_FORMULA_PREFIXES):
        return "'" + text
    return text


def _token_row(token: AccessReviewToken) -> dict[str, object]:
    return {
        "access": "token",
        "organization": token.org_slug or "(platform)",
        "role_or_scopes": " ".join(token.scopes),
        "source": "token",
        "token_name": token.name,
        "token_prefix": token.display_prefix,
        "token_status": token.status,
        "granted_at": token.created_at,
        "expires_at": token.expires_at,
        "last_used_at": token.last_used_at,
        "issued_by": token.issued_by_username,
    }


def to_csv(export: AccessReviewExport) -> str:
    """One row per organization role or token; a user with neither gets one row."""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CSV_COLUMNS, lineterminator="\r\n")
    writer.writeheader()

    def write(row: dict[str, object]) -> None:
        writer.writerow({column: _cell(row.get(column)) for column in CSV_COLUMNS})

    for user in export.users:
        person = {
            "username": user.username,
            "sub": user.sub,
            "email": user.email,
            "user_active": user.is_active,
            "last_login_at": user.last_login_at,
        }
        for membership in user.memberships:
            write(
                person
                | {
                    "access": "organization",
                    "organization": membership.org_slug,
                    "role_or_scopes": membership.role,
                    "source": membership.source,
                    "granted_at": membership.granted_at,
                }
            )
        for token in user.tokens:
            write(person | _token_row(token))
        if not user.memberships and not user.tokens:
            write(person | {"access": "none"})
    for token in export.tokens_without_user:
        write({"username": token.owner_username} | _token_row(token))
    return buffer.getvalue()
