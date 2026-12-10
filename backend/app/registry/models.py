"""SQLAlchemy ORM models and immutability guards for the Agent Capability Registry."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    inspect,
)
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.database.session import Base
from app.ledger.models import UTCDateTime
from app.registry.exceptions import (
    CapabilityImmutabilityError,
    ExecutionImmutabilityError,
)
from app.schemas.registry import AgentStatus, ExecutionStatus

_TERMINAL_STATUS_VALUES = frozenset(
    {
        ExecutionStatus.SUCCEEDED.value,
        ExecutionStatus.FAILED.value,
        ExecutionStatus.TIMED_OUT.value,
        ExecutionStatus.CANCELLED.value,
    }
)

_ALLOWED_EXECUTION_TRANSITIONS: dict[str, frozenset[str]] = {
    ExecutionStatus.PENDING.value: frozenset(
        {ExecutionStatus.RUNNING.value, ExecutionStatus.CANCELLED.value}
    ),
    ExecutionStatus.RUNNING.value: frozenset(
        {
            ExecutionStatus.SUCCEEDED.value,
            ExecutionStatus.FAILED.value,
            ExecutionStatus.TIMED_OUT.value,
            ExecutionStatus.CANCELLED.value,
        }
    ),
}

_CAPABILITY_IMMUTABLE_ATTRS = (
    "capability_id",
    "version",
    "name",
    "description",
    "input_schema_json",
    "output_schema_json",
    "execution_type",
    "required_permissions_json",
    "timeout_seconds",
    "created_at",
    "metadata_json",
)

_EXECUTION_SNAPSHOT_ATTRS = (
    "execution_id",
    "agent_id",
    "agent_version",
    "capability_id",
    "capability_version",
    "handler_key",
    "handler_version",
    "input_payload_json",
    "caller_principal_id",
    "caller_principal_type",
    "caller_issued_by",
    "granted_permissions_json",
    "required_permissions_json",
    "correlation_id",
    "idempotency_key",
    "request_fingerprint",
    "created_at",
)


class Agent(Base):
    """Registered AI or deterministic agent identity and lifecycle state."""

    __tablename__ = "agents"
    __table_args__ = (
        UniqueConstraint("name", name="uq_agents_name"),
        CheckConstraint(
            "status IN ('ACTIVE', 'DISABLED', 'DEPRECATED')",
            name="ck_agents_status_valid",
        ),
    )

    agent_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    agent_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=AgentStatus.ACTIVE.value, index=True
    )
    registered_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    config_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class Capability(Base):
    """Immutable versioned capability contract with declared schemas and permissions."""

    __tablename__ = "capabilities"
    __table_args__ = (
        UniqueConstraint("name", "version", name="uq_capabilities_name_version"),
        CheckConstraint(
            "timeout_seconds > 0 AND timeout_seconds <= 300",
            name="ck_capabilities_timeout_range",
        ),
    )

    capability_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    version: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    input_schema_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    output_schema_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    execution_type: Mapped[str] = mapped_column(String(32), nullable=False)
    required_permissions_json: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    timeout_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class AgentCapability(Base):
    """Soft-disableable many-to-many binding between an agent and an exact capability version."""

    __tablename__ = "agent_capabilities"
    __table_args__ = (
        ForeignKeyConstraint(
            ["capability_id", "capability_version"],
            ["capabilities.capability_id", "capabilities.version"],
            name="fk_agent_cap_capability_version",
        ),
    )

    agent_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("agents.agent_id"), primary_key=True
    )
    capability_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    capability_version: Mapped[str] = mapped_column(String(32), primary_key=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    disabled_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    config_overrides_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    registered_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class CapabilityExecution(Base):
    """Auditable execution snapshot record locked against snapshot mutation and terminal edits."""

    __tablename__ = "capability_executions"
    __table_args__ = (
        UniqueConstraint(
            "caller_principal_id",
            "agent_id",
            "capability_id",
            "capability_version",
            "idempotency_key",
            name="uq_cap_exec_idempotency_scope",
        ),
        CheckConstraint(
            "status IN ('PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'TIMED_OUT', 'CANCELLED')",
            name="ck_cap_exec_status_valid",
        ),
        CheckConstraint(
            "duration_ms IS NULL OR duration_ms >= 0",
            name="ck_cap_exec_duration_non_neg",
        ),
        ForeignKeyConstraint(
            ["capability_id", "capability_version"],
            ["capabilities.capability_id", "capabilities.version"],
            name="fk_cap_exec_capability_version",
        ),
        ForeignKeyConstraint(
            ["agent_id", "capability_id", "capability_version"],
            [
                "agent_capabilities.agent_id",
                "agent_capabilities.capability_id",
                "agent_capabilities.capability_version",
            ],
            name="fk_cap_exec_agent_cap_version",
        ),
    )

    execution_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    agent_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("agents.agent_id"), nullable=False, index=True
    )
    agent_version: Mapped[str] = mapped_column(String(32), nullable=False)
    capability_id: Mapped[str] = mapped_column(String(96), nullable=False, index=True)
    capability_version: Mapped[str] = mapped_column(String(32), nullable=False)
    handler_key: Mapped[str] = mapped_column(String(128), nullable=False)
    handler_version: Mapped[str] = mapped_column(String(32), nullable=False)
    input_payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    output_payload_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=ExecutionStatus.PENDING.value, index=True
    )
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    correlation_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(160), nullable=True)
    request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    caller_principal_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    caller_principal_type: Mapped[str] = mapped_column(String(64), nullable=False)
    caller_issued_by: Mapped[str] = mapped_column(String(128), nullable=False)
    granted_permissions_json: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    required_permissions_json: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, index=True)


def _validate_capability_orm_update(target: Capability) -> None:
    state = inspect(target)
    for attr_name in _CAPABILITY_IMMUTABLE_ATTRS:
        if state.attrs[attr_name].history.has_changes():
            raise CapabilityImmutabilityError(
                f"Capability contract field '{attr_name}' is immutable after registration; "
                "register a new capability version instead."
            )


def _validate_execution_orm_insert(target: CapabilityExecution) -> None:
    if target.status != ExecutionStatus.PENDING.value:
        raise ExecutionImmutabilityError(
            "CapabilityExecution records must start in PENDING status."
        )
    if any(
        value is not None
        for value in (
            target.started_at,
            target.completed_at,
            target.duration_ms,
            target.output_payload_json,
            target.error_code,
            target.error_message,
        )
    ):
        raise ExecutionImmutabilityError(
            "CapabilityExecution records must start with all lifecycle/completion fields unset."
        )


def _validate_execution_orm_update(target: CapabilityExecution) -> None:
    state = inspect(target)
    status_hist = state.attrs["status"].history
    old_status = status_hist.deleted[0] if status_hist.deleted else target.status
    new_status = target.status

    if old_status in _TERMINAL_STATUS_VALUES:
        raise ExecutionImmutabilityError(
            f"Terminal CapabilityExecution '{target.execution_id}' ({old_status}) is immutable."
        )

    for attr_name in _EXECUTION_SNAPSHOT_ATTRS:
        if state.attrs[attr_name].history.has_changes():
            raise ExecutionImmutabilityError(
                f"Execution snapshot field '{attr_name}' is immutable after creation."
            )

    if new_status == old_status or new_status not in _ALLOWED_EXECUTION_TRANSITIONS.get(
        old_status, frozenset()
    ):
        raise ExecutionImmutabilityError(
            f"Invalid CapabilityExecution transition: '{old_status}' -> '{new_status}'."
        )


@event.listens_for(Session, "before_flush")
def _guard_registry_orm_mutations(
    session: Session, _flush_context: Any, _instances: Any
) -> None:
    for obj in session.new:
        if isinstance(obj, CapabilityExecution):
            _validate_execution_orm_insert(obj)

    for obj in session.deleted:
        if isinstance(obj, CapabilityExecution):
            raise ExecutionImmutabilityError(
                "Deleting CapabilityExecution records is forbidden."
            )
        if isinstance(obj, Capability):
            raise CapabilityImmutabilityError(
                "Deleting registered Capability versions is forbidden."
            )
        if isinstance(obj, AgentCapability):
            raise CapabilityImmutabilityError(
                "Deleting AgentCapability associations is forbidden; soft-disable instead."
            )

    for obj in session.dirty:
        if isinstance(obj, Capability) and session.is_modified(obj, include_collections=False):
            _validate_capability_orm_update(obj)
        elif isinstance(obj, CapabilityExecution) and session.is_modified(
            obj, include_collections=False
        ):
            _validate_execution_orm_update(obj)


@event.listens_for(Capability, "before_update")
def _forbid_capability_contract_update(_mapper: Any, _conn: Any, target: Capability) -> None:
    _validate_capability_orm_update(target)


@event.listens_for(Capability, "before_delete")
def _forbid_capability_delete(_mapper: Any, _conn: Any, _target: Capability) -> None:
    raise CapabilityImmutabilityError("Deleting registered Capability versions is forbidden.")


@event.listens_for(AgentCapability, "before_delete")
def _forbid_association_delete(_mapper: Any, _conn: Any, _target: AgentCapability) -> None:
    raise CapabilityImmutabilityError(
        "Deleting AgentCapability associations is forbidden; soft-disable instead."
    )


@event.listens_for(CapabilityExecution, "before_insert")
def _enforce_execution_insert_pending(
    _mapper: Any, _conn: Any, target: CapabilityExecution
) -> None:
    _validate_execution_orm_insert(target)


@event.listens_for(CapabilityExecution, "before_update")
def _enforce_execution_update_guards(
    _mapper: Any, _conn: Any, target: CapabilityExecution
) -> None:
    _validate_execution_orm_update(target)


@event.listens_for(CapabilityExecution, "before_delete")
def _forbid_execution_delete(_mapper: Any, _conn: Any, _target: CapabilityExecution) -> None:
    raise ExecutionImmutabilityError("Deleting CapabilityExecution records is forbidden.")
