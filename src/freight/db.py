"""Database access. All dialect-specific behaviour (engine setup, upsert syntax, SQL date macros) lives here."""

from __future__ import annotations

import re
import time
from collections.abc import Iterable, Sequence
from decimal import Decimal
from pathlib import Path

import pandas as pd
from sqlalchemy import Engine, Table, create_engine, event, inspect, text
from sqlalchemy.engine import Connection, make_url

from freight.config import PROJECT_ROOT


def make_engine(url: str) -> Engine:
    """Create an engine. SQLite: create the parent folder and enforce foreign keys on every connection."""
    parsed = make_url(url)
    if parsed.get_backend_name() == "sqlite" and parsed.database not in (None, "", ":memory:"):
        db_path = Path(parsed.database)
        if not db_path.is_absolute():
            db_path = PROJECT_ROOT / db_path
            parsed = parsed.set(database=str(db_path))
        db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(parsed, future=True, pool_pre_ping=True)
    if engine.dialect.name == "sqlite":

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _record):  # pragma: no cover - trivial
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    return engine


def wait_for_db(engine: Engine, retries: int = 5, backoff_seconds: float = 1.0, logger=None) -> None:
    """Retry the first connection with exponential backoff (e.g. while a Postgres container starts)."""
    for attempt in range(1, retries + 1):
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return
        except Exception as exc:  # noqa: BLE001 - we re-raise after the final attempt
            if attempt == retries:
                raise
            delay = backoff_seconds * 2 ** (attempt - 1)
            if logger:
                logger.warning("database not reachable, retrying", extra={"event": "db_retry", "attempt": attempt,
                                                                           "delay_s": delay, "error": str(exc)})
            time.sleep(delay)


def dialect(conn_or_engine: Connection | Engine) -> str:
    return conn_or_engine.dialect.name


def _insert_for(conn: Connection, table: Table):
    if dialect(conn) == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    elif dialect(conn) == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:  # pragma: no cover
        raise NotImplementedError(f"upsert not implemented for dialect {dialect(conn)}")
    return insert(table)


def upsert(
    conn: Connection,
    table: Table,
    rows: Sequence[dict],
    newer_than_column: str | None = None,
    chunk_size: int = 5000,
) -> None:
    """INSERT ... ON CONFLICT (pk) DO UPDATE, parameterised and executed in chunks.

    If `newer_than_column` is given, an existing row is only overwritten when the incoming value of that
    column is strictly greater (so replaying an old extract can never roll a record backwards).
    """
    if not rows:
        return
    pk_cols = [c.name for c in table.primary_key.columns]
    for start in range(0, len(rows), chunk_size):
        chunk = rows[start : start + chunk_size]
        stmt = _insert_for(conn, table)
        update_cols = {c.name: stmt.excluded[c.name] for c in table.columns if c.name not in pk_cols}
        where = None
        if newer_than_column:
            where = stmt.excluded[newer_than_column] > table.c[newer_than_column]
        if update_cols:
            stmt = stmt.on_conflict_do_update(index_elements=pk_cols, set_=update_cols, where=where)
        else:
            stmt = stmt.on_conflict_do_nothing(index_elements=pk_cols)
        conn.execute(stmt, list(chunk))


def insert_rows(conn: Connection, table: Table, rows: Sequence[dict], chunk_size: int = 5000) -> None:
    """Plain parameterised executemany insert."""
    for start in range(0, len(rows), chunk_size):
        conn.execute(table.insert(), list(rows[start : start + chunk_size]))


def table_exists(engine_or_conn, name: str) -> bool:
    return inspect(engine_or_conn).has_table(name)


# --------------------------------------------------------------------------- SQL macros for model files
# Model files use {{ week_start(col) }}, {{ to_date(col) }} and {{ hours_between(a, b) }} so the same SQL
# runs on both engines. Everything else in sql/models is ANSI SQL.
_MACROS = {
    "sqlite": {
        "week_start": lambda a: f"date({a[0]}, 'weekday 0', '-6 days')",  # Monday of the ISO week
        "to_date": lambda a: f"date({a[0]})",
        "hours_between": lambda a: f"((julianday({a[1]}) - julianday({a[0]})) * 24.0)",
    },
    "postgresql": {
        "week_start": lambda a: f"CAST(date_trunc('week', {a[0]}) AS DATE)",
        "to_date": lambda a: f"CAST({a[0]} AS DATE)",
        "hours_between": lambda a: f"CAST(EXTRACT(EPOCH FROM ({a[1]} - {a[0]})) / 3600.0 AS DOUBLE PRECISION)",
    },
}
_MACRO_RE = re.compile(r"\{\{\s*(\w+)\(([^)]*)\)\s*\}\}")


def render_sql(sql: str, dialect_name: str) -> str:
    """Expand dialect macros in a SQL model file."""
    macros = _MACROS[dialect_name]

    def _sub(m: re.Match) -> str:
        args = [a.strip() for a in m.group(2).split(",")]
        return macros[m.group(1)](args)

    return _MACRO_RE.sub(_sub, sql)


# --------------------------------------------------------------------------- reading
_DATE_COLS_SUFFIX = ("_at",)
_DATE_COLS = {"week_start", "week_end", "booked_date", "booked_week", "delivered_date", "delivered_week",
              "offered_date", "offered_week", "forecast_origin", "watermark_value"}


def read_sql_df(conn_or_engine, sql: str, params: dict | None = None) -> pd.DataFrame:
    """Read a query into pandas and parse timestamp/date columns (SQLite returns them as text)."""
    df = pd.read_sql(text(sql), conn_or_engine, params=params or {})
    return parse_dates(df)


def parse_dates(df: pd.DataFrame, extra: Iterable[str] = ()) -> pd.DataFrame:
    """Parse timestamp/date columns and turn Decimal columns (PostgreSQL NUMERIC) into floats."""
    for col in df.columns:
        if col.endswith(_DATE_COLS_SUFFIX) or col in _DATE_COLS or col in set(extra):
            df[col] = pd.to_datetime(df[col], errors="coerce", format="mixed")
        elif df[col].dtype == object and len(df) and isinstance(df[col].dropna().iloc[0] if df[col].notna().any()
                                                                 else None, Decimal):
            df[col] = df[col].astype(float)
    return df
