"""Resolve a user's membership in an organisation.

Before we know the organisation, row-level security hides every row (there is
no tenant context yet). ``app.resolve_identity`` is a SECURITY DEFINER database
function that performs exactly one privileged lookup - "is this active user a
member of this organisation, and with which role?" - and nothing else.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from insight_engine.domain.enums import OrgRole
from insight_engine.iam.context import SecurityContext

_RESOLVE = text(
    "SELECT org_id, org_slug, org_name, user_id, email, role "
    "FROM app.resolve_identity(:email, :org_slug)"
)


def resolve_identity(
    session_factory: sessionmaker[Session], *, email: str, org_slug: str
) -> SecurityContext | None:
    with session_factory() as session:
        row = session.execute(_RESOLVE, {"email": email, "org_slug": org_slug}).one_or_none()
    if row is None:
        return None
    return SecurityContext(
        org_id=row.org_id,
        org_slug=row.org_slug,
        org_name=row.org_name,
        user_id=row.user_id,
        email=row.email,
        role=OrgRole(row.role),
    )
