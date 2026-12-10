"""Persistence repository for M5 investigations, fenced steps, attempts, and audit records."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from app.investigation.models import (
    FindingExecutionLink,
    Investigation,
    InvestigationEvidence,
    InvestigationFinding,
    InvestigationRecoveryEvent,
    InvestigationReport,
    InvestigationStep,
    InvestigationStepAttempt,
)
from app.registry.models import CapabilityExecution
from app.schemas.investigation import AttemptStatus, InvestigationStatus, StepStatus


class InvestigationRepository:
    """Controlled SQLAlchemy gateway enforcing fenced transitions and append-only history."""

    # --- Read-only M4 CapabilityExecution inspection (zero mutations) ---
    def get_m4_execution(
        self, session: Session, execution_id: str
    ) -> CapabilityExecution | None:
        return session.get(CapabilityExecution, execution_id, populate_existing=True)

    def get_m4_execution_by_idempotency_scope(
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

    # --- Investigation Header ---
    def add_investigation(self, session: Session, investigation: Investigation) -> None:
        session.add(investigation)

    def get_investigation(
        self, session: Session, investigation_id: str
    ) -> Investigation | None:
        return session.get(Investigation, investigation_id, populate_existing=True)

    def get_investigation_by_idempotency_key(
        self, session: Session, idempotency_key: str
    ) -> Investigation | None:
        stmt = select(Investigation).where(Investigation.idempotency_key == idempotency_key)
        return session.scalar(stmt)

    def list_investigations(
        self,
        session: Session,
        *,
        run_id: str | None = None,
        status: InvestigationStatus | None = None,
        limit: int = 100,
    ) -> list[Investigation]:
        stmt = select(Investigation)
        if run_id is not None:
            stmt = stmt.where(Investigation.run_id == run_id)
        if status is not None:
            stmt = stmt.where(Investigation.status == status.value)
        stmt = stmt.order_by(
            Investigation.created_at.asc(), Investigation.investigation_id.asc()
        ).limit(limit)
        return list(session.scalars(stmt).all())

    def transition_investigation_status(
        self,
        session: Session,
        investigation_id: str,
        *,
        allowed_from: tuple[InvestigationStatus, ...],
        target_status: InvestigationStatus,
        now: datetime,
        started_at: datetime | None = None,
        completed_at: datetime | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> bool:
        values: dict[str, Any] = {
            "status": target_status.value,
            "updated_at": now,
        }
        if started_at is not None:
            values["started_at"] = started_at
        if completed_at is not None:
            values["completed_at"] = completed_at
        if error_code is not None:
            values["error_code"] = error_code
        if error_message is not None:
            values["error_message"] = error_message

        stmt = (
            update(Investigation)
            .where(
                Investigation.investigation_id == investigation_id,
                Investigation.status.in_([s.value for s in allowed_from]),
            )
            .values(**values)
        )
        result = session.execute(stmt)
        return result.rowcount == 1

    # --- Steps & Lease Fencing ---
    def add_steps(self, session: Session, steps: list[InvestigationStep]) -> None:
        session.add_all(steps)

    def get_step(self, session: Session, step_id: str) -> InvestigationStep | None:
        return session.get(InvestigationStep, step_id, populate_existing=True)

    def list_steps_for_investigation(
        self, session: Session, investigation_id: str
    ) -> list[InvestigationStep]:
        stmt = (
            select(InvestigationStep)
            .where(InvestigationStep.investigation_id == investigation_id)
            .order_by(InvestigationStep.step_order.asc())
        )
        return list(session.scalars(stmt).all())

    def claim_step_lease(
        self,
        session: Session,
        step_id: str,
        *,
        allowed_statuses: tuple[StepStatus, ...],
        now: datetime,
        lease_owner: str,
        lease_token: str,
        lease_expires_at: datetime,
    ) -> int | None:
        """Atomically claim or reclaim a step lease, advancing fencing_token."""
        stmt = (
            update(InvestigationStep)
            .where(
                InvestigationStep.step_id == step_id,
                InvestigationStep.status.in_([s.value for s in allowed_statuses]),
                or_(
                    InvestigationStep.lease_expires_at.is_(None),
                    InvestigationStep.lease_expires_at <= now,
                ),
            )
            .values(
                status=StepStatus.RUNNING.value,
                lease_owner=lease_owner,
                lease_token=lease_token,
                lease_expires_at=lease_expires_at,
                fencing_token=InvestigationStep.fencing_token + 1,
                updated_at=now,
            )
        )
        result = session.execute(stmt)
        if result.rowcount != 1:
            return None
        refreshed = self.get_step(session, step_id)
        return refreshed.fencing_token if refreshed is not None else None

    def increment_step_attempt_count(
        self,
        session: Session,
        step_id: str,
        *,
        fencing_token: int,
        now: datetime,
    ) -> bool:
        stmt = (
            update(InvestigationStep)
            .where(
                InvestigationStep.step_id == step_id,
                InvestigationStep.fencing_token == fencing_token,
                InvestigationStep.status == StepStatus.RUNNING.value,
            )
            .values(
                attempt_count=InvestigationStep.attempt_count + 1,
                updated_at=now,
            )
        )
        result = session.execute(stmt)
        return result.rowcount == 1

    def transition_step_to_awaiting_recovery(
        self,
        session: Session,
        step_id: str,
        *,
        fencing_token: int,
        now: datetime,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> bool:
        stmt = (
            update(InvestigationStep)
            .where(
                InvestigationStep.step_id == step_id,
                InvestigationStep.fencing_token == fencing_token,
                InvestigationStep.status.in_(
                    [StepStatus.RUNNING.value, StepStatus.AWAITING_RECOVERY.value]
                ),
            )
            .values(
                status=StepStatus.AWAITING_RECOVERY.value,
                lease_owner=None,
                lease_token=None,
                lease_expires_at=None,
                error_code=error_code,
                error_message=error_message,
                updated_at=now,
            )
        )
        result = session.execute(stmt)
        return result.rowcount == 1

    def transition_step_to_succeeded(
        self,
        session: Session,
        step_id: str,
        *,
        fencing_token: int,
        winning_attempt_id: str,
        winning_execution_id: str,
        output_payload_json: dict[str, Any],
        completed_at: datetime,
    ) -> bool:
        stmt = (
            update(InvestigationStep)
            .where(
                InvestigationStep.step_id == step_id,
                InvestigationStep.fencing_token == fencing_token,
                InvestigationStep.status.in_(
                    [StepStatus.RUNNING.value, StepStatus.AWAITING_RECOVERY.value]
                ),
            )
            .values(
                status=StepStatus.SUCCEEDED.value,
                winning_attempt_id=winning_attempt_id,
                winning_execution_id=winning_execution_id,
                output_payload_json=output_payload_json,
                lease_owner=None,
                lease_token=None,
                lease_expires_at=None,
                error_code=None,
                error_message=None,
                completed_at=completed_at,
                updated_at=completed_at,
            )
        )
        result = session.execute(stmt)
        return result.rowcount == 1

    def transition_step_to_failed(
        self,
        session: Session,
        step_id: str,
        *,
        fencing_token: int,
        error_code: str,
        error_message: str,
        completed_at: datetime,
    ) -> bool:
        stmt = (
            update(InvestigationStep)
            .where(
                InvestigationStep.step_id == step_id,
                InvestigationStep.fencing_token == fencing_token,
                InvestigationStep.status.in_(
                    [StepStatus.RUNNING.value, StepStatus.AWAITING_RECOVERY.value]
                ),
            )
            .values(
                status=StepStatus.FAILED.value,
                lease_owner=None,
                lease_token=None,
                lease_expires_at=None,
                error_code=error_code,
                error_message=error_message,
                completed_at=completed_at,
                updated_at=completed_at,
            )
        )
        result = session.execute(stmt)
        return result.rowcount == 1

    # --- Step Attempts (strict PLANNED -> DISPATCHED -> SUCCEEDED/FAILED/UNRESOLVED_ORPHANED) ---
    def add_attempt(self, session: Session, attempt: InvestigationStepAttempt) -> None:
        session.add(attempt)

    def get_attempt(
        self, session: Session, attempt_id: str
    ) -> InvestigationStepAttempt | None:
        return session.get(InvestigationStepAttempt, attempt_id, populate_existing=True)

    def get_latest_attempt_for_step(
        self, session: Session, step_id: str
    ) -> InvestigationStepAttempt | None:
        stmt = (
            select(InvestigationStepAttempt)
            .where(InvestigationStepAttempt.step_id == step_id)
            .order_by(InvestigationStepAttempt.attempt_number.desc())
            .limit(1)
        )
        return session.scalar(stmt)

    def list_attempts_for_investigation(
        self, session: Session, investigation_id: str
    ) -> list[InvestigationStepAttempt]:
        stmt = (
            select(InvestigationStepAttempt)
            .where(InvestigationStepAttempt.investigation_id == investigation_id)
            .order_by(
                InvestigationStepAttempt.step_id.asc(),
                InvestigationStepAttempt.attempt_number.asc(),
            )
        )
        return list(session.scalars(stmt).all())

    def transition_attempt_planned_to_dispatched(
        self,
        session: Session,
        attempt_id: str,
        *,
        dispatch_worker_instance_id: str,
        dispatched_at: datetime,
    ) -> bool:
        stmt = (
            update(InvestigationStepAttempt)
            .where(
                InvestigationStepAttempt.attempt_id == attempt_id,
                InvestigationStepAttempt.status == AttemptStatus.PLANNED.value,
            )
            .values(
                status=AttemptStatus.DISPATCHED.value,
                dispatch_worker_instance_id=dispatch_worker_instance_id,
                dispatched_at=dispatched_at,
            )
        )
        result = session.execute(stmt)
        return result.rowcount == 1

    def bind_attempt_m4_execution_id(
        self,
        session: Session,
        attempt_id: str,
        *,
        m4_execution_id: str,
    ) -> bool:
        """Write-once bind of m4_execution_id while attempt is DISPATCHED."""
        stmt = (
            update(InvestigationStepAttempt)
            .where(
                InvestigationStepAttempt.attempt_id == attempt_id,
                InvestigationStepAttempt.status == AttemptStatus.DISPATCHED.value,
                InvestigationStepAttempt.m4_execution_id.is_(None),
            )
            .values(m4_execution_id=m4_execution_id)
        )
        result = session.execute(stmt)
        return result.rowcount == 1

    def transition_attempt_dispatched_to_succeeded(
        self,
        session: Session,
        attempt_id: str,
        *,
        m4_execution_id: str,
        completed_at: datetime,
    ) -> bool:
        stmt = (
            update(InvestigationStepAttempt)
            .where(
                InvestigationStepAttempt.attempt_id == attempt_id,
                InvestigationStepAttempt.status == AttemptStatus.DISPATCHED.value,
                or_(
                    InvestigationStepAttempt.m4_execution_id.is_(None),
                    InvestigationStepAttempt.m4_execution_id == m4_execution_id,
                ),
            )
            .values(
                status=AttemptStatus.SUCCEEDED.value,
                m4_execution_id=m4_execution_id,
                completed_at=completed_at,
                error_code=None,
                error_message=None,
            )
        )
        result = session.execute(stmt)
        return result.rowcount == 1

    def transition_attempt_dispatched_to_terminal_failure(
        self,
        session: Session,
        attempt_id: str,
        *,
        target_status: AttemptStatus,
        error_code: str,
        error_message: str,
        completed_at: datetime,
        m4_execution_id: str | None = None,
    ) -> bool:
        if target_status not in (
            AttemptStatus.FAILED,
            AttemptStatus.UNRESOLVED_ORPHANED,
        ):
            raise ValueError(f"Unsupported failure attempt status: {target_status}")

        conditions = [
            InvestigationStepAttempt.attempt_id == attempt_id,
            InvestigationStepAttempt.status == AttemptStatus.DISPATCHED.value,
        ]
        values: dict[str, Any] = {
            "status": target_status.value,
            "error_code": error_code,
            "error_message": error_message,
            "completed_at": completed_at,
        }
        if m4_execution_id is not None:
            conditions.append(
                or_(
                    InvestigationStepAttempt.m4_execution_id.is_(None),
                    InvestigationStepAttempt.m4_execution_id == m4_execution_id,
                )
            )
            values["m4_execution_id"] = m4_execution_id

        stmt = update(InvestigationStepAttempt).where(*conditions).values(**values)
        result = session.execute(stmt)
        return result.rowcount == 1

    # --- Append-only recovery history, evidence, findings, links, reports ---
    def add_recovery_event(
        self, session: Session, recovery_event: InvestigationRecoveryEvent
    ) -> None:
        session.add(recovery_event)

    def list_recovery_events_for_investigation(
        self, session: Session, investigation_id: str
    ) -> list[InvestigationRecoveryEvent]:
        stmt = (
            select(InvestigationRecoveryEvent)
            .where(InvestigationRecoveryEvent.investigation_id == investigation_id)
            .order_by(
                InvestigationRecoveryEvent.recorded_at.asc(),
                InvestigationRecoveryEvent.recovery_event_id.asc(),
            )
        )
        return list(session.scalars(stmt).all())

    def get_evidence_by_key(
        self, session: Session, investigation_id: str, evidence_key: str
    ) -> InvestigationEvidence | None:
        stmt = select(InvestigationEvidence).where(
            InvestigationEvidence.investigation_id == investigation_id,
            InvestigationEvidence.evidence_key == evidence_key,
        )
        return session.scalar(stmt)

    def add_evidence(self, session: Session, evidence: InvestigationEvidence) -> None:
        session.add(evidence)

    def list_evidence_for_investigation(
        self, session: Session, investigation_id: str
    ) -> list[InvestigationEvidence]:
        stmt = (
            select(InvestigationEvidence)
            .where(InvestigationEvidence.investigation_id == investigation_id)
            .order_by(
                InvestigationEvidence.created_at.asc(),
                InvestigationEvidence.evidence_id.asc(),
            )
        )
        return list(session.scalars(stmt).all())

    def get_finding_by_fingerprint(
        self, session: Session, investigation_id: str, finding_fingerprint: str
    ) -> InvestigationFinding | None:
        stmt = select(InvestigationFinding).where(
            InvestigationFinding.investigation_id == investigation_id,
            InvestigationFinding.finding_fingerprint == finding_fingerprint,
        )
        return session.scalar(stmt)

    def add_finding(self, session: Session, finding: InvestigationFinding) -> None:
        session.add(finding)

    def list_findings_for_investigation(
        self, session: Session, investigation_id: str
    ) -> list[InvestigationFinding]:
        stmt = (
            select(InvestigationFinding)
            .where(InvestigationFinding.investigation_id == investigation_id)
            .order_by(
                InvestigationFinding.created_at.asc(),
                InvestigationFinding.finding_id.asc(),
            )
        )
        return list(session.scalars(stmt).all())

    def get_finding_execution_link(
        self, session: Session, finding_id: str, m4_execution_id: str
    ) -> FindingExecutionLink | None:
        stmt = select(FindingExecutionLink).where(
            FindingExecutionLink.finding_id == finding_id,
            FindingExecutionLink.m4_execution_id == m4_execution_id,
        )
        return session.scalar(stmt)

    def add_finding_execution_link(
        self, session: Session, link: FindingExecutionLink
    ) -> None:
        session.add(link)

    def list_finding_links_for_investigation(
        self, session: Session, investigation_id: str
    ) -> list[FindingExecutionLink]:
        stmt = (
            select(FindingExecutionLink)
            .where(FindingExecutionLink.investigation_id == investigation_id)
            .order_by(
                FindingExecutionLink.recorded_at.asc(),
                FindingExecutionLink.link_id.asc(),
            )
        )
        return list(session.scalars(stmt).all())

    def get_report_for_investigation(
        self, session: Session, investigation_id: str
    ) -> InvestigationReport | None:
        stmt = select(InvestigationReport).where(
            InvestigationReport.investigation_id == investigation_id
        )
        return session.scalar(stmt)

    def add_report(self, session: Session, report: InvestigationReport) -> None:
        session.add(report)
