"""Engine, sessions and schema. SQLite for a single machine, Postgres for several instances or serverless."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from sqlalchemy import Connection, CursorResult, Engine, Result, create_engine, delete, event, inspect, literal, text
from sqlalchemy.engine.url import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import DefaultClause

from .models import Base, RevokedSession, WebhookEvent, utcnow

BUSY_TIMEOUT_MS = 5000
SCHEMA_LOCK_KEY = 7_300_511
# Small pools and a recycle time keep a serverless function from holding connections the database drops.
POOL_SIZE = 3
POOL_OVERFLOW = 2
POOL_RECYCLE_SECONDS = 300


def _is_memory(database: str | None) -> bool:
    return database in (None, "", ":memory:")


def _configure_sqlite(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def on_connect(dbapi_connection: Any, _record: Any) -> None:
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        cursor.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        cursor.execute("PRAGMA journal_mode = WAL")
        cursor.execute("PRAGMA synchronous = NORMAL")
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.close()

    @event.listens_for(engine, "begin")
    def on_begin(connection: Any) -> None:
        # A write lock from the first statement turns a race between two writers into a wait, never a stale read.
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def make_engine(url: str) -> Engine:
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite":
        return create_engine(
            url,
            pool_pre_ping=True,
            pool_size=POOL_SIZE,
            max_overflow=POOL_OVERFLOW,
            pool_recycle=POOL_RECYCLE_SECONDS,
            hide_parameters=True,
        )
    if _is_memory(parsed.database):
        engine = create_engine(
            url, connect_args={"check_same_thread": False}, poolclass=StaticPool, hide_parameters=True
        )
    else:
        assert parsed.database is not None
        Path(parsed.database).expanduser().parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(url, connect_args={"check_same_thread": False}, hide_parameters=True)
    _configure_sqlite(engine)
    return engine


def affected(result: Result[Any]) -> int:
    """The number of rows an UPDATE or DELETE touched."""
    return cast("CursorResult[Any]", result).rowcount


def _add_missing_columns(connection: Connection) -> list[str]:
    """Add columns that a newer version of the models has and an older database lacks. Never drops or alters."""
    added: list[str] = []
    inspector = inspect(connection)
    dialect = connection.dialect
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue
        present = {column["name"] for column in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in present:
                continue
            clause = f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {column.type.compile(dialect=dialect)}'
            default = column.server_default
            if isinstance(default, DefaultClause):
                expression = literal(default.arg) if isinstance(default.arg, str) else default.arg
                rendered = expression.compile(dialect=dialect, compile_kwargs={"literal_binds": True})
                clause += f" DEFAULT {rendered}"
                if not column.nullable:
                    clause += " NOT NULL"
            connection.exec_driver_sql(clause)
            added.append(f"{table.name}.{column.name}")
    return added


def ensure_schema(engine: Engine) -> list[str]:
    """Create missing tables and add missing columns. Safe to run from several instances at once."""
    with engine.begin() as connection:
        if connection.dialect.name == "postgresql":
            connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SCHEMA_LOCK_KEY})
        Base.metadata.create_all(connection)
        return _add_missing_columns(connection)


class Database:
    def __init__(self, url: str) -> None:
        self.engine = make_engine(url)
        self.factory = sessionmaker(self.engine, expire_on_commit=False)
        self.upgraded = ensure_schema(self.engine)

    @contextmanager
    def session(self) -> Iterator[Session]:
        with self.factory() as session:
            yield session

    def claim_event(self, event_id: str, event_name: str, sent_message_id: str | None = None) -> bool:
        """Record a webhook event id. False means another delivery already claimed it."""
        with self.session() as session:
            session.add(
                WebhookEvent(id=event_id, event=event_name, sent_message_id=sent_message_id, received_at=utcnow())
            )
            try:
                session.commit()
            except IntegrityError:
                return False
        return True

    def release_event(self, event_id: str) -> None:
        """Forget a claim after the handler failed, so Sent's retry is processed instead of dropped."""
        with self.session() as session:
            session.execute(delete(WebhookEvent).where(WebhookEvent.id == event_id))
            session.commit()

    def revoke_session(self, session_id: str, expires_at: datetime) -> None:
        """Record a signed out console session until `expires_at`. Rows that have expired are removed."""
        with self.session() as session:
            session.execute(delete(RevokedSession).where(RevokedSession.expires_at < utcnow()))
            if session.get(RevokedSession, session_id) is None:
                try:
                    with session.begin_nested():
                        session.add(RevokedSession(id=session_id, expires_at=expires_at))
                except IntegrityError:
                    pass
            session.commit()

    def session_revoked(self, session_id: str) -> bool:
        with self.session() as session:
            found = session.get(RevokedSession, session_id) is not None
            session.rollback()
            return found

    def ping(self) -> bool:
        try:
            with self.session() as session:
                session.execute(text("SELECT 1"))
        except Exception:
            return False
        return True

    def dispose(self) -> None:
        self.engine.dispose()
