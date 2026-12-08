"""Warehouse DDL and bulk loading, run as the ``ie_ingest`` role (D-20).

Layout per organisation::

    schema  wh_<org>                owned by ie_ingest
    role    ie_reader_<org>         NOLOGIN; USAGE on the schema, SELECT on its tables
    table   wh_<org>.ds_<id>_v<n>   one immutable table per dataset version
    view    wh_<org>.<dataset>      friendly name -> current version's table

The application role (``ie_app``) has no privileges here at all. Analytical
queries (Phase 4) will run with the organisation's reader role, so even a
query that names another organisation's schema is refused by PostgreSQL.

Every identifier is passed through ``psycopg.sql.Identifier``, which quotes it.
Names are also normalised (``naming.py``), but quoting is what makes them safe:
never rely on input cleaning alone to prevent SQL injection.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

import psycopg
from psycopg import sql

from insight_engine.core.errors import DataQualityError
from insight_engine.core.logging import get_logger
from insight_engine.ingestion.naming import QUERY_ROLE, reader_role_for

ROW_ID = "_row_id"
SOURCE_LINE = "_source_line"
INTERNAL_COLUMNS = (ROW_ID, SOURCE_LINE)

log = get_logger(__name__)


@dataclass(frozen=True)
class WarehouseColumn:
    name: str
    postgres_type: str  # one of type_detection.POSTGRES_TYPES values (fixed list)


@dataclass(frozen=True)
class TextStats:
    non_null: int
    distinct: int
    has_whitespace: bool
    max_length: int


_ALLOWED_TYPES = frozenset(
    {"boolean", "bigint", "numeric", "date", "timestamp", "timestamptz", "text"}
)


def ensure_org_warehouse(conn: psycopg.Connection, schema: str) -> str:
    """Create the organisation's schema and reader role if missing. Idempotent.

    An advisory lock serialises concurrent workers provisioning the same
    organisation (CREATE ROLE has no IF NOT EXISTS). Returns the reader role.
    """
    role = reader_role_for(schema)
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"provision:{schema}",))
        cur.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
        if cur.fetchone() is None:
            cur.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        cur.execute(
            sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                sql.Identifier(schema), sql.Identifier(role)
            )
        )
        # Tables and views created later by ie_ingest in this schema are
        # readable by the reader role automatically.
        cur.execute(
            sql.SQL("ALTER DEFAULT PRIVILEGES IN SCHEMA {} GRANT SELECT ON TABLES TO {}").format(
                sql.Identifier(schema), sql.Identifier(role)
            )
        )
        # The query role may *switch to* the reader role (SET ROLE) but does not
        # inherit its privileges, so without SET ROLE it can read nothing (D-24).
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (QUERY_ROLE,))
        if cur.fetchone() is not None:
            cur.execute(
                sql.SQL("GRANT {} TO {} WITH INHERIT FALSE, SET TRUE").format(
                    sql.Identifier(role), sql.Identifier(QUERY_ROLE)
                )
            )
        else:  # pragma: no cover - only before the 3b infrastructure change is applied
            log.warning("query_role_missing", role=QUERY_ROLE, reader_role=role)
    return role


def create_version_table(
    conn: psycopg.Connection, schema: str, table: str, columns: Sequence[WarehouseColumn]
) -> None:
    """(Re)create an empty version table. Dropping first makes a retried job safe."""
    for column in columns:
        if column.postgres_type not in _ALLOWED_TYPES:
            raise ValueError(f"unexpected column type {column.postgres_type!r}")
    definitions = [
        sql.SQL("{} bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY").format(
            sql.Identifier(ROW_ID)
        ),
        sql.SQL("{} bigint NOT NULL").format(sql.Identifier(SOURCE_LINE)),
    ] + [
        # The type comes from a fixed allow-list above, so sql.SQL is safe here.
        sql.SQL("{} {}").format(sql.Identifier(c.name), sql.SQL(c.postgres_type))
        for c in columns
    ]
    target = sql.Identifier(schema, table)
    with conn.cursor() as cur:
        cur.execute(sql.SQL("DROP TABLE IF EXISTS {} CASCADE").format(target))
        cur.execute(sql.SQL("CREATE TABLE {} ({})").format(target, sql.SQL(", ").join(definitions)))


def copy_rows(
    conn: psycopg.Connection,
    schema: str,
    table: str,
    column_names: Sequence[str],
    rows: Iterable[Sequence[object]],
) -> int:
    """Stream rows into the table with COPY. Each row is (source_line, *values).

    COPY sends rows in one continuous stream instead of one INSERT per row:
    typically 10-50x faster for bulk loads.
    """
    statement = sql.SQL("COPY {} ({}) FROM STDIN").format(
        sql.Identifier(schema, table),
        sql.SQL(", ").join(sql.Identifier(n) for n in (SOURCE_LINE, *column_names)),
    )
    count = 0
    try:
        with conn.cursor() as cur, cur.copy(statement) as copy:
            for row in rows:
                copy.write_row(row)
                count += 1
    except psycopg.errors.DataError as exc:
        # A value the type detector accepted but PostgreSQL rejected (e.g. out of
        # range). This is a property of the file: retrying will not help.
        raise DataQualityError(
            "A value could not be stored with its detected type.",
            detail=str(exc).splitlines()[0],
        ) from exc
    return count


def text_column_stats(
    conn: psycopg.Connection, schema: str, table: str, columns: Sequence[str]
) -> dict[str, TextStats]:
    """One scan computing per-column statistics used to classify text columns."""
    if not columns:
        return {}
    parts: list[sql.Composable] = []
    for name in columns:
        col = sql.Identifier(name)
        parts.append(
            sql.SQL(
                "count({c}), count(DISTINCT {c}), coalesce(bool_or({c} ~ '\\s'), false), "
                "coalesce(max(length({c})), 0)"
            ).format(c=col)
        )
    query = sql.SQL("SELECT {} FROM {}").format(
        sql.SQL(", ").join(parts), sql.Identifier(schema, table)
    )
    with conn.cursor() as cur:
        cur.execute(query)
        values = cur.fetchone()
    if values is None:  # pragma: no cover - an aggregate always returns one row
        return {}
    return {
        name: TextStats(
            non_null=int(values[i * 4]),
            distinct=int(values[i * 4 + 1]),
            has_whitespace=bool(values[i * 4 + 2]),
            max_length=int(values[i * 4 + 3]),
        )
        for i, name in enumerate(columns)
    }


def replace_view(
    conn: psycopg.Connection, schema: str, view: str, table: str, column_names: Sequence[str]
) -> None:
    """Point the dataset's friendly view at a version table.

    DROP + CREATE (not CREATE OR REPLACE) because a new version may have
    different columns. Both run in one transaction, so readers see either the
    old view or the new one, never no view.
    """
    columns = sql.SQL(", ").join(sql.Identifier(n) for n in column_names)
    with conn.cursor() as cur:
        cur.execute(sql.SQL("DROP VIEW IF EXISTS {}").format(sql.Identifier(schema, view)))
        cur.execute(
            sql.SQL("CREATE VIEW {} AS SELECT {} FROM {}").format(
                sql.Identifier(schema, view), columns, sql.Identifier(schema, table)
            )
        )


def drop_table(conn: psycopg.Connection, schema: str, table: str) -> None:
    with conn.cursor() as cur:
        cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(schema, table)))
