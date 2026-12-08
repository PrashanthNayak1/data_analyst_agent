"""Unit of Work: one database transaction with a tenant context.

Pattern: all changes made inside ``with UnitOfWork(...) as uow:`` are committed
together when the block ends normally, or rolled back together if it raises.
That gives atomicity ("all or nothing") for a request or a job step.

Tenant context: at the start of the transaction we run::

    SELECT set_config('app.current_org_id', '<org uuid>', true)

``true`` means *transaction-local*: the setting disappears at COMMIT/ROLLBACK,
so a pooled connection can never leak one tenant's context into the next
request. Row-level security policies read this setting; if it is missing,
policies match no rows (fail closed).
"""

from __future__ import annotations

import uuid
from types import TracebackType
from typing import Self

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

TENANT_SETTING = "app.current_org_id"


class UnitOfWork:
    def __init__(self, session_factory: sessionmaker[Session], org_id: uuid.UUID | None) -> None:
        self._session_factory = session_factory
        self._org_id = org_id
        self._session: Session | None = None

    @property
    def session(self) -> Session:
        if self._session is None:
            raise RuntimeError("UnitOfWork used outside a 'with' block")
        return self._session

    def __enter__(self) -> Self:
        self._session = self._session_factory()
        self._session.begin()
        if self._org_id is not None:
            self._session.execute(
                text("SELECT set_config(:name, :org_id, true)"),
                {"name": TENANT_SETTING, "org_id": str(self._org_id)},
            )
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        session = self.session
        try:
            if exc_type is None:
                session.commit()
            else:
                session.rollback()
        finally:
            session.close()
            self._session = None
