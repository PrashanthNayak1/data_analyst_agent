"""``GET /api/v1/me`` - who am I, in which organisation, with which role.

The organisation is read back through a tenant-scoped Unit of Work, so this
endpoint also proves end to end that row-level security lets a session see
its own organisation.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import select

from insight_engine.api.dependencies import SecurityContextDep, SessionFactoryDep
from insight_engine.core.errors import NotFoundError
from insight_engine.domain.enums import OrgRole
from insight_engine.persistence.models import Organization
from insight_engine.persistence.unit_of_work import UnitOfWork

router = APIRouter(prefix="/api/v1", tags=["identity"])


class UserOut(BaseModel):
    id: uuid.UUID
    email: str


class OrganizationOut(BaseModel):
    id: uuid.UUID
    slug: str
    name: str


class MeResponse(BaseModel):
    user: UserOut
    organization: OrganizationOut
    role: OrgRole


@router.get("/me", response_model=MeResponse)
def me(context: SecurityContextDep, session_factory: SessionFactoryDep) -> MeResponse:
    with UnitOfWork(session_factory, context.org_id) as uow:
        org = uow.session.scalars(
            select(Organization).where(Organization.id == context.org_id)
        ).one_or_none()
    if org is None:  # would indicate an RLS or data integrity problem
        raise NotFoundError(detail=f"organization {context.org_id} not visible")
    return MeResponse(
        user=UserOut(id=context.user_id, email=context.email),
        organization=OrganizationOut(id=org.id, slug=org.slug, name=org.name),
        role=context.role,
    )
