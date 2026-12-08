"""Development seed data: one organisation, one user, one admin membership.

Runs as the schema owner (``ie_migrator``), which is not subject to the RLS
policies (policies apply to ``ie_app``). Idempotent: running it twice changes
nothing (``ON CONFLICT DO NOTHING``).
"""

from __future__ import annotations

import uuid

from sqlalchemy import Engine, text

from insight_engine.core.ids import uuid7
from insight_engine.domain.enums import OrgRole


def warehouse_schema_for(slug: str) -> str:
    """Derive the per-organisation warehouse schema name, e.g. ``dev-org`` -> ``wh_dev_org``."""
    return "wh_" + slug.replace("-", "_")


def seed_dev_identity(
    engine: Engine,
    *,
    org_slug: str,
    org_name: str,
    user_email: str,
    role: OrgRole = OrgRole.ORG_ADMIN,
) -> tuple[uuid.UUID, uuid.UUID]:
    """Create (or find) the organisation, user and membership. Returns (org_id, user_id)."""
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO app.organizations (id, slug, name, warehouse_schema) "
                "VALUES (:id, :slug, :name, :schema) ON CONFLICT (slug) DO NOTHING"
            ),
            {
                "id": uuid7(),
                "slug": org_slug,
                "name": org_name,
                "schema": warehouse_schema_for(org_slug),
            },
        )
        org_id: uuid.UUID = conn.execute(
            text("SELECT id FROM app.organizations WHERE slug = :slug"), {"slug": org_slug}
        ).scalar_one()

        conn.execute(
            text(
                "INSERT INTO app.users (id, email, display_name) VALUES (:id, :email, :name) "
                "ON CONFLICT (email) DO NOTHING"
            ),
            {"id": uuid7(), "email": user_email, "name": "Development User"},
        )
        user_id: uuid.UUID = conn.execute(
            text("SELECT id FROM app.users WHERE email = :email"), {"email": user_email}
        ).scalar_one()

        conn.execute(
            text(
                "INSERT INTO app.memberships (id, org_id, user_id, role) "
                "VALUES (:id, :org_id, :user_id, :role) ON CONFLICT (org_id, user_id) DO NOTHING"
            ),
            {"id": uuid7(), "org_id": org_id, "user_id": user_id, "role": role.value},
        )
    return org_id, user_id
