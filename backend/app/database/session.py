"""Database engine, session factory, and schema initialization for Hold Court."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

DEFAULT_SQLITE_URL = "sqlite:///./holdcourt_dev.db"

_APPEND_ONLY_TABLES = (
    "ledger_sales",
    "ledger_events",
    "ledger_evidence",
    "ledger_approvals",
    "ledger_event_evidence",
)


class Base(DeclarativeBase):
    """Shared SQLAlchemy declarative base for Hold Court ORM models."""


def _configure_sqlite_connection(dbapi_connection: Any, _connection_record: Any) -> None:
    """Enable SQLite foreign key enforcement and busy timeout per connection."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
    finally:
        cursor.close()


def create_db_engine(database_url: str | None = None, *, echo: bool = False) -> Engine:
    """Create a SQLAlchemy engine configured for SQLite (local) or PostgreSQL (prod)."""
    resolved_url = database_url or os.getenv("DATABASE_URL") or DEFAULT_SQLITE_URL
    connect_args: dict[str, Any] = {}
    if resolved_url.startswith("sqlite"):
        connect_args = {"check_same_thread": False, "timeout": 30}

    engine = create_engine(
        resolved_url,
        echo=echo,
        future=True,
        connect_args=connect_args,
    )

    if engine.dialect.name == "sqlite":
        event.listen(engine, "connect", _configure_sqlite_connection)

    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a configured SQLAlchemy sessionmaker bound to the provided engine."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def _install_sqlite_append_only_triggers(engine: Engine) -> None:
    """Install BEFORE UPDATE / BEFORE DELETE triggers on append-only SQLite tables."""
    with engine.begin() as conn:
        for table_name in _APPEND_ONLY_TABLES:
            conn.execute(
                text(
                    f"""
                    CREATE TRIGGER IF NOT EXISTS prevent_update_{table_name}
                    BEFORE UPDATE ON {table_name}
                    BEGIN
                        SELECT RAISE(ABORT, 'Append-only violation: updates are forbidden on {table_name}');
                    END;
                    """
                )
            )
            conn.execute(
                text(
                    f"""
                    CREATE TRIGGER IF NOT EXISTS prevent_delete_{table_name}
                    BEFORE DELETE ON {table_name}
                    BEGIN
                        SELECT RAISE(ABORT, 'Append-only violation: deletes are forbidden on {table_name}');
                    END;
                    """
                )
            )


def init_db(engine: Engine) -> None:
    """Create database tables and append-only database triggers where supported."""
    import app.ledger.models  # noqa: F401 - register M2 ledger ORM models
    import app.simulator.models  # noqa: F401 - register M3 simulator ORM models

    Base.metadata.create_all(bind=engine)
    if engine.dialect.name == "sqlite":
        _install_sqlite_append_only_triggers(engine)


@contextmanager
def session_scope(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """Provide a transactional session scope that rolls back on exception."""
    session = session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
