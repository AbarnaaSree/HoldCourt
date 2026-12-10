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
    "investigation_recovery_events",
    "investigation_evidence",
    "investigation_findings",
    "finding_execution_links",
    "investigation_reports",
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


def _install_sqlite_registry_triggers(engine: Engine) -> None:
    """Install SQLite triggers protecting M4 capability contracts, associations, and executions."""
    with engine.begin() as conn:
        # 1. Capability versions are contract-immutable (only is_enabled & updated_at may change)
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS prevent_contract_update_capabilities
                BEFORE UPDATE ON capabilities
                WHEN NEW.capability_id != OLD.capability_id
                    OR NEW.version != OLD.version
                    OR NEW.name != OLD.name
                    OR NEW.description != OLD.description
                    OR NEW.input_schema_json != OLD.input_schema_json
                    OR NEW.output_schema_json != OLD.output_schema_json
                    OR NEW.execution_type != OLD.execution_type
                    OR NEW.required_permissions_json != OLD.required_permissions_json
                    OR NEW.timeout_seconds != OLD.timeout_seconds
                    OR NEW.created_at != OLD.created_at
                    OR NEW.metadata_json != OLD.metadata_json
                BEGIN
                    SELECT RAISE(ABORT, 'Capability contract fields are immutable after registration');
                END;
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS prevent_delete_capabilities
                BEFORE DELETE ON capabilities
                BEGIN
                    SELECT RAISE(ABORT, 'Deleting registered capability versions is forbidden');
                END;
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS prevent_delete_agent_capabilities
                BEFORE DELETE ON agent_capabilities
                BEGIN
                    SELECT RAISE(ABORT, 'Deleting agent_capabilities is forbidden; soft-disable instead');
                END;
                """
            )
        )

        # 2. Execution records must start strictly in PENDING with all lifecycle/completion fields unset
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS enforce_insert_pending_capability_executions
                BEFORE INSERT ON capability_executions
                WHEN NEW.status != 'PENDING'
                    OR NEW.started_at IS NOT NULL
                    OR NEW.completed_at IS NOT NULL
                    OR NEW.duration_ms IS NOT NULL
                    OR NEW.output_payload_json IS NOT NULL
                    OR NEW.error_code IS NOT NULL
                    OR NEW.error_message IS NOT NULL
                BEGIN
                    SELECT RAISE(ABORT, 'capability_executions must insert in PENDING with completion fields unset');
                END;
                """
            )
        )

        # 3. Execution deletions are always forbidden
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS prevent_delete_capability_executions
                BEFORE DELETE ON capability_executions
                BEGIN
                    SELECT RAISE(ABORT, 'Deleting capability_executions records is forbidden');
                END;
                """
            )
        )

        # 4. Terminal execution records are completely immutable
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS prevent_terminal_update_capability_executions
                BEFORE UPDATE ON capability_executions
                WHEN OLD.status IN ('SUCCEEDED', 'FAILED', 'TIMED_OUT', 'CANCELLED')
                BEGIN
                    SELECT RAISE(ABORT, 'Terminal capability_executions records are immutable');
                END;
                """
            )
        )

        # 5. Snapshot fields are immutable from initial creation onward
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS prevent_snapshot_mutation_capability_executions
                BEFORE UPDATE ON capability_executions
                WHEN NEW.execution_id != OLD.execution_id
                    OR NEW.agent_id != OLD.agent_id
                    OR NEW.agent_version != OLD.agent_version
                    OR NEW.capability_id != OLD.capability_id
                    OR NEW.capability_version != OLD.capability_version
                    OR NEW.handler_key != OLD.handler_key
                    OR NEW.handler_version != OLD.handler_version
                    OR NEW.input_payload_json != OLD.input_payload_json
                    OR NEW.caller_principal_id != OLD.caller_principal_id
                    OR NEW.caller_principal_type != OLD.caller_principal_type
                    OR NEW.caller_issued_by != OLD.caller_issued_by
                    OR NEW.granted_permissions_json != OLD.granted_permissions_json
                    OR NEW.required_permissions_json != OLD.required_permissions_json
                    OR NEW.correlation_id != OLD.correlation_id
                    OR NEW.idempotency_key IS NOT OLD.idempotency_key
                    OR NEW.request_fingerprint IS NOT OLD.request_fingerprint
                    OR NEW.created_at != OLD.created_at
                BEGIN
                    SELECT RAISE(ABORT, 'Execution snapshot fields are immutable after creation');
                END;
                """
            )
        )

        # 6. Transition-specific lifecycle & completion field enforcement
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS enforce_lifecycle_transition_capability_executions
                BEFORE UPDATE ON capability_executions
                WHEN NOT (
                    (
                        OLD.status = 'PENDING' AND NEW.status = 'RUNNING'
                        AND NEW.started_at IS NOT NULL
                        AND NEW.completed_at IS NULL
                        AND NEW.duration_ms IS NULL
                        AND NEW.output_payload_json IS NULL
                        AND NEW.error_code IS NULL
                        AND NEW.error_message IS NULL
                    )
                    OR (
                        OLD.status = 'PENDING' AND NEW.status = 'CANCELLED'
                        AND NEW.started_at IS NULL
                        AND NEW.completed_at IS NOT NULL
                        AND NEW.duration_ms IS NOT NULL
                        AND NEW.duration_ms >= 0
                        AND NEW.output_payload_json IS NULL
                        AND NEW.error_code IS NOT NULL
                        AND NEW.error_message IS NOT NULL
                    )
                    OR (
                        OLD.status = 'RUNNING' AND NEW.status = 'SUCCEEDED'
                        AND NEW.started_at IS OLD.started_at
                        AND NEW.completed_at IS NOT NULL
                        AND NEW.duration_ms IS NOT NULL
                        AND NEW.duration_ms >= 0
                        AND NEW.output_payload_json IS NOT NULL
                        AND NEW.error_code IS NULL
                        AND NEW.error_message IS NULL
                    )
                    OR (
                        OLD.status = 'RUNNING' AND NEW.status IN ('FAILED', 'TIMED_OUT', 'CANCELLED')
                        AND NEW.started_at IS OLD.started_at
                        AND NEW.completed_at IS NOT NULL
                        AND NEW.duration_ms IS NOT NULL
                        AND NEW.duration_ms >= 0
                        AND NEW.output_payload_json IS NULL
                        AND NEW.error_code IS NOT NULL
                        AND NEW.error_message IS NOT NULL
                    )
                )
                BEGIN
                    SELECT RAISE(ABORT, 'Invalid capability_executions lifecycle transition or field set');
                END;
                """
            )
        )


def _install_sqlite_investigation_triggers(engine: Engine) -> None:
    """Install SQLite triggers protecting M5 investigation attempts, steps, and headers."""
    with engine.begin() as conn:
        # 1. investigation_step_attempts must insert in PLANNED with dispatch/execution/completion unset
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS enforce_insert_planned_investigation_step_attempts
                BEFORE INSERT ON investigation_step_attempts
                WHEN NEW.status != 'PLANNED'
                    OR NEW.dispatch_worker_instance_id IS NOT NULL
                    OR NEW.m4_execution_id IS NOT NULL
                    OR NEW.dispatched_at IS NOT NULL
                    OR NEW.completed_at IS NOT NULL
                    OR NEW.error_code IS NOT NULL
                    OR NEW.error_message IS NOT NULL
                BEGIN
                    SELECT RAISE(ABORT, 'investigation_step_attempts must insert in PLANNED with dispatch/completion fields unset');
                END;
                """
            )
        )

        # 2. Deletions forbidden on attempts, steps, and investigations
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS prevent_delete_investigation_step_attempts
                BEFORE DELETE ON investigation_step_attempts
                BEGIN
                    SELECT RAISE(ABORT, 'Deleting investigation_step_attempts records is forbidden');
                END;
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS prevent_delete_investigation_steps
                BEFORE DELETE ON investigation_steps
                BEGIN
                    SELECT RAISE(ABORT, 'Deleting investigation_steps records is forbidden');
                END;
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS prevent_delete_investigations
                BEFORE DELETE ON investigations
                BEGIN
                    SELECT RAISE(ABORT, 'Deleting investigations records is forbidden');
                END;
                """
            )
        )

        # 3. Terminal attempts are completely immutable
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS prevent_terminal_update_investigation_step_attempts
                BEFORE UPDATE ON investigation_step_attempts
                WHEN OLD.status IN ('SUCCEEDED', 'FAILED', 'UNRESOLVED_ORPHANED')
                BEGIN
                    SELECT RAISE(ABORT, 'Terminal investigation_step_attempts records are immutable');
                END;
                """
            )
        )

        # 4. Snapshot fields and write-once dispatch/execution IDs are locked
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS prevent_snapshot_mutation_investigation_step_attempts
                BEFORE UPDATE ON investigation_step_attempts
                WHEN NEW.attempt_id != OLD.attempt_id
                    OR NEW.investigation_id != OLD.investigation_id
                    OR NEW.step_id != OLD.step_id
                    OR NEW.attempt_number != OLD.attempt_number
                    OR NEW.idempotency_key != OLD.idempotency_key
                    OR NEW.input_fingerprint != OLD.input_fingerprint
                    OR NEW.normalized_input_json != OLD.normalized_input_json
                    OR NEW.resolved_agent_id != OLD.resolved_agent_id
                    OR NEW.resolved_capability_id != OLD.resolved_capability_id
                    OR NEW.resolved_capability_version != OLD.resolved_capability_version
                    OR NEW.caller_principal_id != OLD.caller_principal_id
                    OR NEW.fencing_token != OLD.fencing_token
                    OR NEW.created_by_runtime_instance_id != OLD.created_by_runtime_instance_id
                    OR NEW.created_at != OLD.created_at
                    OR (OLD.dispatch_worker_instance_id IS NOT NULL AND NEW.dispatch_worker_instance_id IS NOT OLD.dispatch_worker_instance_id)
                    OR (OLD.m4_execution_id IS NOT NULL AND NEW.m4_execution_id IS NOT OLD.m4_execution_id)
                    OR (OLD.dispatched_at IS NOT NULL AND NEW.dispatched_at IS NOT OLD.dispatched_at)
                BEGIN
                    SELECT RAISE(ABORT, 'Attempt snapshot or write-once fields cannot be mutated');
                END;
                """
            )
        )

        # 5. Strictly enforce allowed attempt lifecycle transitions
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS enforce_lifecycle_transition_investigation_step_attempts
                BEFORE UPDATE ON investigation_step_attempts
                WHEN NOT (
                    (
                        OLD.status = 'PLANNED' AND NEW.status = 'DISPATCHED'
                        AND NEW.dispatch_worker_instance_id IS NOT NULL
                        AND NEW.dispatched_at IS NOT NULL
                        AND NEW.completed_at IS NULL
                        AND NEW.error_code IS NULL
                        AND NEW.error_message IS NULL
                    )
                    OR (
                        OLD.status = 'DISPATCHED' AND NEW.status = 'DISPATCHED'
                        AND OLD.m4_execution_id IS NULL
                        AND NEW.m4_execution_id IS NOT NULL
                        AND NEW.dispatch_worker_instance_id IS OLD.dispatch_worker_instance_id
                        AND NEW.dispatched_at IS OLD.dispatched_at
                        AND NEW.completed_at IS NULL
                        AND NEW.error_code IS NULL
                        AND NEW.error_message IS NULL
                    )
                    OR (
                        OLD.status = 'DISPATCHED' AND NEW.status = 'SUCCEEDED'
                        AND NEW.m4_execution_id IS NOT NULL
                        AND NEW.dispatch_worker_instance_id IS OLD.dispatch_worker_instance_id
                        AND NEW.dispatched_at IS OLD.dispatched_at
                        AND NEW.completed_at IS NOT NULL
                        AND NEW.error_code IS NULL
                        AND NEW.error_message IS NULL
                    )
                    OR (
                        OLD.status = 'DISPATCHED' AND NEW.status IN ('FAILED', 'UNRESOLVED_ORPHANED')
                        AND NEW.dispatch_worker_instance_id IS OLD.dispatch_worker_instance_id
                        AND NEW.dispatched_at IS OLD.dispatched_at
                        AND NEW.completed_at IS NOT NULL
                        AND NEW.error_code IS NOT NULL
                        AND NEW.error_message IS NOT NULL
                    )
                )
                BEGIN
                    SELECT RAISE(ABORT, 'Invalid investigation_step_attempts lifecycle transition or field set');
                END;
                """
            )
        )

        # 6. Terminal steps and investigations are immutable; snapshot fields locked
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS prevent_terminal_update_investigation_steps
                BEFORE UPDATE ON investigation_steps
                WHEN OLD.status IN ('SUCCEEDED', 'FAILED', 'SKIPPED')
                BEGIN
                    SELECT RAISE(ABORT, 'Terminal investigation_steps records are immutable');
                END;
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS prevent_snapshot_mutation_investigation_steps
                BEFORE UPDATE ON investigation_steps
                WHEN NEW.step_id != OLD.step_id
                    OR NEW.investigation_id != OLD.investigation_id
                    OR NEW.step_order != OLD.step_order
                    OR NEW.step_name != OLD.step_name
                    OR NEW.agent_id != OLD.agent_id
                    OR NEW.capability_id != OLD.capability_id
                    OR NEW.capability_version IS NOT OLD.capability_version
                    OR NEW.created_at != OLD.created_at
                BEGIN
                    SELECT RAISE(ABORT, 'investigation_steps snapshot fields are immutable');
                END;
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS prevent_terminal_update_investigations
                BEFORE UPDATE ON investigations
                WHEN OLD.status IN ('COMPLETED', 'INDETERMINATE', 'FAILED', 'CANCELLED')
                BEGIN
                    SELECT RAISE(ABORT, 'Terminal investigations records are immutable');
                END;
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TRIGGER IF NOT EXISTS prevent_snapshot_mutation_investigations
                BEFORE UPDATE ON investigations
                WHEN NEW.investigation_id != OLD.investigation_id
                    OR NEW.run_id != OLD.run_id
                    OR NEW.subject_transaction_id != OLD.subject_transaction_id
                    OR NEW.subject_creator_id != OLD.subject_creator_id
                    OR NEW.subject_buyer_id != OLD.subject_buyer_id
                    OR NEW.subject_sale_id IS NOT OLD.subject_sale_id
                    OR NEW.correlation_id != OLD.correlation_id
                    OR NEW.idempotency_key IS NOT OLD.idempotency_key
                    OR NEW.request_fingerprint IS NOT OLD.request_fingerprint
                    OR NEW.caller_principal_id != OLD.caller_principal_id
                    OR NEW.created_by_runtime_instance_id != OLD.created_by_runtime_instance_id
                    OR NEW.max_step_attempts != OLD.max_step_attempts
                    OR NEW.query_limit != OLD.query_limit
                    OR NEW.created_at != OLD.created_at
                BEGIN
                    SELECT RAISE(ABORT, 'investigations snapshot fields are immutable');
                END;
                """
            )
        )


def init_db(engine: Engine) -> None:
    """Create database tables and append-only database triggers where supported."""
    import app.ledger.models  # noqa: F401 - register M2 ledger ORM models
    import app.simulator.models  # noqa: F401 - register M3 simulator ORM models
    import app.registry.models  # noqa: F401 - register M4 registry ORM models
    import app.investigation.models  # noqa: F401 - register M5 investigation ORM models

    Base.metadata.create_all(bind=engine)
    if engine.dialect.name == "sqlite":
        _install_sqlite_append_only_triggers(engine)
        _install_sqlite_registry_triggers(engine)
        _install_sqlite_investigation_triggers(engine)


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
