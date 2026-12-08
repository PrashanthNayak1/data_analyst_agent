"""The security context: who is making this request, for which organisation.

It is created once by trusted code (authentication) and then passed down.
Repositories and tools take their tenant from here - never from request
bodies or LLM output (docs/architecture/07-security-architecture.md section 4).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from insight_engine.domain.enums import OrgRole


@dataclass(frozen=True, slots=True)
class SecurityContext:
    org_id: uuid.UUID
    org_slug: str
    org_name: str
    user_id: uuid.UUID
    email: str
    role: OrgRole
