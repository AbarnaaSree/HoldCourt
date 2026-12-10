"""Persistence repository for Agent Capability Registry entities and transitions."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.registry.models import Agent, AgentCapability, Capability, CapabilityExecution
from app.schemas.registry import AgentStatus, ExecutionStatus


class RegistryRepository:
    """Controlled SQLAlchemy gateway preserving contract and execution immutability."""

    # --- Agent operations ---
    def add_agent(self, session: Session, agent: Agent) -> None:
        session.add(agent)

    def get_agent(self, session: Session, agent_id: str) -> Agent | None:
        return session.get(Agent, agent_id)

    def get_agent_by_name(self, session: Session, name: str) -> Agent | None:
        stmt = select(Agent).where(Agent.name == name)
        return session.scalar(stmt)

    def list_agents(
        self,
        session: Session,
        *,
        status: AgentStatus | None = None,
        agent_type: str | None = None,
    ) -> list[Agent]:
        stmt = select(Agent)
        if status is not None:
            stmt = stmt.where(Agent.status == status.value)
        if agent_type is not None:
            stmt = stmt.where(Agent.agent_type == agent_type)
        stmt = stmt.order_by(Agent.registered_at.asc(), Agent.agent_id.asc())
        return list(session.scalars(stmt).all())

    # --- Capability version operations ---
    def add_capability(self, session: Session, capability: Capability) -> None:
        session.add(capability)

    def get_capability(
        self, session: Session, capability_id: str, version: str
    ) -> Capability | None:
        return session.get(Capability, (capability_id, version))

    def get_capability_by_name_version(
        self, session: Session, name: str, version: str
    ) -> Capability | None:
        stmt = select(Capability).where(
            Capability.name == name, Capability.version == version
        )
        return session.scalar(stmt)

    def list_capabilities(
        self,
        session: Session,
        *,
        capability_id: str | None = None,
        only_enabled: bool = False,
    ) -> list[Capability]:
        stmt = select(Capability)
        if capability_id is not None:
            stmt = stmt.where(Capability.capability_id == capability_id)
        if only_enabled:
            stmt = stmt.where(Capability.is_enabled.is_(True))
        stmt = stmt.order_by(Capability.capability_id.asc(), Capability.version.asc())
        return list(session.scalars(stmt).all())

    # --- Agent-Capability association operations (soft-disable only, no deletion) ---
    def add_association(self, session: Session, assoc: AgentCapability) -> None:
        session.add(assoc)

    def get_association(
        self,
        session: Session,
        agent_id: str,
        capability_id: str,
        capability_version: str,
    ) -> AgentCapability | None:
        return session.get(
            AgentCapability, (agent_id, capability_id, capability_version)
        )

    def list_associations_for_agent(
        self, session: Session, agent_id: str
    ) -> list[AgentCapability]:
        stmt = (
            select(AgentCapability)
            .where(AgentCapability.agent_id == agent_id)
            .order_by(
                AgentCapability.capability_id.asc(),
                AgentCapability.capability_version.asc(),
            )
        )
        return list(session.scalars(stmt).all())

    def list_associations_for_capability(
        self,
        session: Session,
        capability_id: str,
        *,
        capability_version: str | None = None,
        only_enabled: bool = True,
    ) -> list[AgentCapability]:
        stmt = select(AgentCapability).where(
            AgentCapability.capability_id == capability_id
        )
        if capability_version is not None:
            stmt = stmt.where(
                AgentCapability.capability_version == capability_version
            )
        if only_enabled:
            stmt = stmt.where(AgentCapability.is_enabled.is_(True))
        stmt = stmt.order_by(AgentCapability.agent_id.asc())
        return list(session.scalars(stmt).all())

    # --- Execution audit operations (atomic conditional transitions only) ---
    def add_execution(self, session: Session, execution: CapabilityExecution) -> None:
        session.add(execution)

    def get_execution(
        self, session: Session, execution_id: str
    ) -> CapabilityExecution | None:
        return session.get(CapabilityExecution, execution_id, populate_existing=True)

    def get_execution_by_idempotency_scope(
        self,
        session: Session,
        *,
        caller_principal_id: str,
        agent_id: str,
        capability_id: str,
        capability_version: str,
        idempotency_key: str,
    ) -> CapabilityExecution | None:
        stmt = select(CapabilityExecution).where(
            CapabilityExecution.caller_principal_id == caller_principal_id,
            CapabilityExecution.agent_id == agent_id,
            CapabilityExecution.capability_id == capability_id,
            CapabilityExecution.capability_version == capability_version,
            CapabilityExecution.idempotency_key == idempotency_key,
        )
        return session.scalar(stmt)

    def transition_pending_to_running(
        self, session: Session, execution_id: str, *, started_at: datetime
    ) -> bool:
        stmt = (
            update(CapabilityExecution)
            .where(
                CapabilityExecution.execution_id == execution_id,
                CapabilityExecution.status == ExecutionStatus.PENDING.value,
            )
            .values(
                status=ExecutionStatus.RUNNING.value,
                started_at=started_at,
            )
        )
        result = session.execute(stmt)
        return result.rowcount == 1

    def transition_pending_to_cancelled(
        self,
        session: Session,
        execution_id: str,
        *,
        completed_at: datetime,
        duration_ms: int,
        error_code: str,
        error_message: str,
    ) -> bool:
        stmt = (
            update(CapabilityExecution)
            .where(
                CapabilityExecution.execution_id == execution_id,
                CapabilityExecution.status == ExecutionStatus.PENDING.value,
            )
            .values(
                status=ExecutionStatus.CANCELLED.value,
                completed_at=completed_at,
                duration_ms=duration_ms,
                error_code=error_code,
                error_message=error_message,
            )
        )
        result = session.execute(stmt)
        return result.rowcount == 1

    def transition_running_to_succeeded(
        self,
        session: Session,
        execution_id: str,
        *,
        output_payload_json: dict[str, Any],
        completed_at: datetime,
        duration_ms: int,
    ) -> bool:
        stmt = (
            update(CapabilityExecution)
            .where(
                CapabilityExecution.execution_id == execution_id,
                CapabilityExecution.status == ExecutionStatus.RUNNING.value,
            )
            .values(
                status=ExecutionStatus.SUCCEEDED.value,
                output_payload_json=output_payload_json,
                completed_at=completed_at,
                duration_ms=duration_ms,
            )
        )
        result = session.execute(stmt)
        return result.rowcount == 1

    def transition_running_to_terminal_failure(
        self,
        session: Session,
        execution_id: str,
        *,
        target_status: ExecutionStatus,
        error_code: str,
        error_message: str,
        completed_at: datetime,
        duration_ms: int,
    ) -> bool:
        if target_status not in (
            ExecutionStatus.FAILED,
            ExecutionStatus.TIMED_OUT,
            ExecutionStatus.CANCELLED,
        ):
            raise ValueError(f"Unsupported failure status: {target_status}")
        stmt = (
            update(CapabilityExecution)
            .where(
                CapabilityExecution.execution_id == execution_id,
                CapabilityExecution.status == ExecutionStatus.RUNNING.value,
            )
            .values(
                status=target_status.value,
                error_code=error_code,
                error_message=error_message,
                completed_at=completed_at,
                duration_ms=duration_ms,
            )
        )
        result = session.execute(stmt)
        return result.rowcount == 1

    def list_executions(
        self,
        session: Session,
        *,
        agent_id: str | None = None,
        capability_id: str | None = None,
        status: ExecutionStatus | None = None,
        correlation_id: str | None = None,
    ) -> list[CapabilityExecution]:
        stmt = select(CapabilityExecution)
        if agent_id is not None:
            stmt = stmt.where(CapabilityExecution.agent_id == agent_id)
        if capability_id is not None:
            stmt = stmt.where(CapabilityExecution.capability_id == capability_id)
        if status is not None:
            stmt = stmt.where(CapabilityExecution.status == status.value)
        if correlation_id is not None:
            stmt = stmt.where(CapabilityExecution.correlation_id == correlation_id)
        stmt = stmt.order_by(
            CapabilityExecution.created_at.asc(),
            CapabilityExecution.execution_id.asc(),
        )
        return list(session.scalars(stmt).all())
