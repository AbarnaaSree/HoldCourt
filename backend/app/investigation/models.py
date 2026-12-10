"""SQLAlchemy ORM models and immutability guards for the M5 Investigation Engine."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    inspect,
)
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.database.session import Base
from app.investigation.exceptions import InvestigationImmutabilityError
from app.ledger.models import UTCDateTime
from app.schemas.investigation import (
    AttemptStatus,
    InvestigationStatus,
    StepStatus,
)

_TERMINAL_INVESTIGATION_VALUES = frozenset(
    {
        InvestigationStatus.COMPLETED.value,
        InvestigationStatus.INDETERMINATE.value,
        InvestigationStatus.FAILED.value,
        InvestigationStatus.CANCELLED.value,
    }
)

_TERMINAL_STEP_VALUES = frozenset(
    {
        StepStatus.SUCCEEDED.value,
        StepStatus.FAILED.value,
        StepStatus.SKIPPED.value,
    }
)

_TERMINAL_ATTEMPT_VALUES = frozenset(
    {
        AttemptStatus.SUCCEEDED.value,
        AttemptStatus.FAILED.value,
        AttemptStatus.UNRESOLVED_ORPHANED.value,
    }
)

_ATTEMPT_IMMUTABLE_SNAPSHOT_ATTRS = (
    "attempt_id",
    "investigation_id",
    "step_id",
    "attempt_number",
    "idempotency_key",
    "input_fingerprint",
    "normalized_input_json",
    "resolved_agent_id",
    "resolved_capability_id",
    "resolved_capability_version",
    "caller_principal_id",
    "fencing_token",
    "created_by_runtime_instance_id",
    "created_at",
)

_INVESTIGATION_IMMUTABLE_SNAPSHOT_ATTRS = (
    "investigation_id",
    "run_id",
    "subject_transaction_id",
    "subject_creator_id",
    "subject_buyer_id",
    "subject_sale_id",
    "correlation_id",
    "idempotency_key",
    "request_fingerprint",
    "caller_principal_id",
    "created_by_runtime_instance_id",
    "max_step_attempts",
    "query_limit",
    "created_at",
)

_STEP_IMMUTABLE_SNAPSHOT_ATTRS = (
    "step_id",
    "investigation_id",
    "step_order",
    "step_name",
    "agent_id",
    "capability_id",
    "capability_version",
    "created_at",
)


class Investigation(Base):
    """Autonomous transaction investigation workflow header."""

    __tablename__ = "investigations"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_investigations_idempotency_key"),
        CheckConstraint(
            "status IN ('PENDING', 'RUNNING', 'AWAITING_RECOVERY', 'COMPLETED', "
            "'INDETERMINATE', 'FAILED', 'CANCELLED')",
            name="ck_investigations_status_valid",
        ),
        CheckConstraint(
            "max_step_attempts >= 1 AND max_step_attempts <= 10",
            name="ck_investigations_max_attempts_range",
        ),
        CheckConstraint(
            "query_limit >= 1 AND query_limit <= 500",
            name="ck_investigations_query_limit_range",
        ),
        ForeignKeyConstraint(
            ["run_id", "subject_transaction_id"],
            ["sim_transactions.run_id", "sim_transactions.transaction_id"],
            name="fk_investigations_run_transaction",
        ),
        ForeignKeyConstraint(
            ["run_id", "subject_creator_id"],
            ["sim_creators.run_id", "sim_creators.creator_id"],
            name="fk_investigations_run_creator",
        ),
        ForeignKeyConstraint(
            ["run_id", "subject_buyer_id"],
            ["sim_buyers.run_id", "sim_buyers.buyer_id"],
            name="fk_investigations_run_buyer",
        ),
    )

    investigation_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sim_runs.run_id"), nullable=False, index=True
    )
    subject_transaction_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("sim_transactions.transaction_id"), nullable=False, index=True
    )
    subject_creator_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("sim_creators.creator_id"), nullable=False, index=True
    )
    subject_buyer_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("sim_buyers.buyer_id"), nullable=False, index=True
    )
    subject_sale_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("ledger_sales.sale_id"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=InvestigationStatus.PENDING.value, index=True
    )
    correlation_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(160), nullable=True)
    request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    caller_principal_id: Mapped[str] = mapped_column(String(128), nullable=False)
    created_by_runtime_instance_id: Mapped[str] = mapped_column(String(96), nullable=False)
    max_step_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    query_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=200)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, index=True)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class InvestigationStep(Base):
    """Fenced investigation workflow step bound to a deterministic capability."""

    __tablename__ = "investigation_steps"
    __table_args__ = (
        UniqueConstraint(
            "investigation_id", "step_order", name="uq_investigation_steps_inv_order"
        ),
        UniqueConstraint(
            "investigation_id", "step_name", name="uq_investigation_steps_inv_name"
        ),
        CheckConstraint("step_order >= 1", name="ck_investigation_steps_order_pos"),
        CheckConstraint("fencing_token >= 0", name="ck_investigation_steps_fencing_non_neg"),
        CheckConstraint("attempt_count >= 0", name="ck_investigation_steps_attempts_non_neg"),
        CheckConstraint(
            "status IN ('PENDING', 'RUNNING', 'AWAITING_RECOVERY', 'SUCCEEDED', 'FAILED', 'SKIPPED')",
            name="ck_investigation_steps_status_valid",
        ),
    )

    step_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    investigation_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("investigations.investigation_id"), nullable=False, index=True
    )
    step_order: Mapped[int] = mapped_column(Integer, nullable=False)
    step_name: Mapped[str] = mapped_column(String(64), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(96), nullable=False)
    capability_id: Mapped[str] = mapped_column(String(96), nullable=False)
    capability_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=StepStatus.PENDING.value, index=True
    )
    lease_owner: Mapped[str | None] = mapped_column(String(96), nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(96), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    fencing_token: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    winning_attempt_id: Mapped[str | None] = mapped_column(String(96), nullable=True)
    winning_execution_id: Mapped[str | None] = mapped_column(String(96), nullable=True)
    output_payload_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class InvestigationStepAttempt(Base):
    """Single-row attempt record with immutable snapshot and write-once dispatch/execution IDs."""

    __tablename__ = "investigation_step_attempts"
    __table_args__ = (
        UniqueConstraint(
            "investigation_id",
            "step_id",
            "attempt_number",
            name="uq_step_attempts_inv_step_num",
        ),
        UniqueConstraint("idempotency_key", name="uq_step_attempts_idempotency_key"),
        CheckConstraint("attempt_number >= 1", name="ck_step_attempts_num_positive"),
        CheckConstraint("fencing_token >= 1", name="ck_step_attempts_fencing_positive"),
        CheckConstraint(
            "status IN ('PLANNED', 'DISPATCHED', 'SUCCEEDED', 'FAILED', 'UNRESOLVED_ORPHANED')",
            name="ck_step_attempts_status_valid",
        ),
    )

    attempt_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    investigation_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("investigations.investigation_id"), nullable=False, index=True
    )
    step_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("investigation_steps.step_id"), nullable=False, index=True
    )
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)
    input_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    normalized_input_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    resolved_agent_id: Mapped[str] = mapped_column(String(96), nullable=False)
    resolved_capability_id: Mapped[str] = mapped_column(String(96), nullable=False)
    resolved_capability_version: Mapped[str] = mapped_column(String(32), nullable=False)
    caller_principal_id: Mapped[str] = mapped_column(String(128), nullable=False)
    fencing_token: Mapped[int] = mapped_column(Integer, nullable=False)
    created_by_runtime_instance_id: Mapped[str] = mapped_column(String(96), nullable=False)
    dispatch_worker_instance_id: Mapped[str | None] = mapped_column(String(96), nullable=True)
    m4_execution_id: Mapped[str | None] = mapped_column(String(96), nullable=True, index=True)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=AttemptStatus.PLANNED.value, index=True
    )
    dispatched_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class InvestigationRecoveryEvent(Base):
    """Append-only recovery and reconciliation audit history."""

    __tablename__ = "investigation_recovery_events"

    recovery_event_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    investigation_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("investigations.investigation_id"), nullable=False, index=True
    )
    step_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("investigation_steps.step_id"), nullable=False, index=True
    )
    attempt_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("investigation_step_attempts.attempt_id"), nullable=False, index=True
    )
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    m4_execution_id: Mapped[str | None] = mapped_column(String(96), nullable=True)
    observed_m4_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    observed_m4_started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    prior_lease_token: Mapped[str | None] = mapped_column(String(96), nullable=True)
    recovery_runtime_instance_id: Mapped[str] = mapped_column(String(96), nullable=False)
    disposition: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, index=True)


class InvestigationEvidence(Base):
    """Append-only verified evidence item scoped to an investigation."""

    __tablename__ = "investigation_evidence"
    __table_args__ = (
        UniqueConstraint(
            "investigation_id",
            "evidence_fingerprint",
            name="uq_inv_evidence_inv_fingerprint",
        ),
        UniqueConstraint(
            "investigation_id",
            "evidence_key",
            name="uq_inv_evidence_inv_key",
        ),
    )

    evidence_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    investigation_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("investigations.investigation_id"), nullable=False, index=True
    )
    evidence_key: Mapped[str] = mapped_column(String(160), nullable=False)
    evidence_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    source_table: Mapped[str] = mapped_column(String(64), nullable=False)
    source_record_id: Mapped[str] = mapped_column(String(96), nullable=False)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    verification_status: Mapped[str] = mapped_column(String(32), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    payload_snapshot_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class InvestigationFinding(Base):
    """Append-only deduplicated investigation finding keyed by deterministic fingerprint."""

    __tablename__ = "investigation_findings"
    __table_args__ = (
        UniqueConstraint(
            "investigation_id",
            "finding_fingerprint",
            name="uq_investigation_findings_inv_fingerprint",
        ),
        CheckConstraint(
            "confidence_score >= 0 AND confidence_score <= 100",
            name="ck_investigation_findings_confidence_range",
        ),
        Index(
            "ix_investigation_findings_inv_cap_code",
            "investigation_id",
            "capability_id",
            "finding_code",
        ),
    )

    finding_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    investigation_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("investigations.investigation_id"), nullable=False, index=True
    )
    capability_id: Mapped[str] = mapped_column(String(96), nullable=False, index=True)
    finding_code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(String(32), nullable=False)
    is_benign_signal: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    score_contribution: Mapped[int] = mapped_column(Integer, nullable=False)
    confidence_score: Mapped[int] = mapped_column(Integer, nullable=False)
    finding_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    subject_identifiers_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    evidence_identifiers_json: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    metrics_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    first_step_id: Mapped[str] = mapped_column(String(96), nullable=False)
    first_execution_id: Mapped[str | None] = mapped_column(String(96), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class FindingExecutionLink(Base):
    """Append-only provenance link mapping deduplicated findings to M4 executions."""

    __tablename__ = "finding_execution_links"
    __table_args__ = (
        UniqueConstraint(
            "finding_id",
            "m4_execution_id",
            name="uq_finding_exec_links_finding_exec",
        ),
    )

    link_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    investigation_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("investigations.investigation_id"), nullable=False, index=True
    )
    finding_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("investigation_findings.finding_id"), nullable=False, index=True
    )
    step_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("investigation_steps.step_id"), nullable=False
    )
    attempt_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("investigation_step_attempts.attempt_id"), nullable=False
    )
    m4_execution_id: Mapped[str] = mapped_column(String(96), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class InvestigationReport(Base):
    """Append-only persisted investigation risk assessment report."""

    __tablename__ = "investigation_reports"
    __table_args__ = (
        UniqueConstraint("investigation_id", name="uq_investigation_reports_investigation"),
        CheckConstraint(
            "risk_score >= 0 AND risk_score <= 100",
            name="ck_investigation_reports_risk_range",
        ),
        CheckConstraint(
            "confidence_score >= 0 AND confidence_score <= 100",
            name="ck_investigation_reports_confidence_range",
        ),
        CheckConstraint(
            "risk_band IN ('MINIMAL', 'LOW', 'MODERATE', 'ELEVATED', 'HIGH', 'INDETERMINATE')",
            name="ck_investigation_reports_band_valid",
        ),
    )

    report_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    investigation_id: Mapped[str] = mapped_column(
        String(96), ForeignKey("investigations.investigation_id"), nullable=False, index=True
    )
    risk_score: Mapped[int] = mapped_column(Integer, nullable=False)
    confidence_score: Mapped[int] = mapped_column(Integer, nullable=False)
    risk_band: Mapped[str] = mapped_column(String(32), nullable=False)
    recommended_action: Mapped[str] = mapped_column(String(64), nullable=False)
    is_indeterminate: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    indeterminate_reasons_json: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    score_breakdown_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    baseline_coverage_summary_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    finding_count: Mapped[int] = mapped_column(Integer, nullable=False)
    verified_evidence_count: Mapped[int] = mapped_column(Integer, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    report_payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


# --- ORM Immutability & Lifecycle Enforcement ---

_APPEND_ONLY_INVESTIGATION_MODELS = (
    InvestigationRecoveryEvent,
    InvestigationEvidence,
    InvestigationFinding,
    FindingExecutionLink,
    InvestigationReport,
)


def _validate_attempt_orm_insert(target: InvestigationStepAttempt) -> None:
    if target.status != AttemptStatus.PLANNED.value:
        raise InvestigationImmutabilityError(
            "InvestigationStepAttempt records must start in PLANNED status."
        )
    if any(
        val is not None
        for val in (
            target.dispatch_worker_instance_id,
            target.m4_execution_id,
            target.dispatched_at,
            target.completed_at,
            target.error_code,
            target.error_message,
        )
    ):
        raise InvestigationImmutabilityError(
            "PLANNED InvestigationStepAttempt must have dispatch, execution, and completion fields unset."
        )


def _validate_attempt_orm_update(target: InvestigationStepAttempt) -> None:
    state = inspect(target)
    status_hist = state.attrs["status"].history
    old_status = status_hist.deleted[0] if status_hist.deleted else target.status
    new_status = target.status

    if old_status in _TERMINAL_ATTEMPT_VALUES:
        raise InvestigationImmutabilityError(
            f"Terminal InvestigationStepAttempt '{target.attempt_id}' ({old_status}) is immutable."
        )

    for attr_name in _ATTEMPT_IMMUTABLE_SNAPSHOT_ATTRS:
        if state.attrs[attr_name].history.has_changes():
            raise InvestigationImmutabilityError(
                f"Attempt snapshot field '{attr_name}' is immutable after creation."
            )

    # Write-once enforcement for dispatch_worker_instance_id, m4_execution_id, and dispatched_at
    for write_once_attr in (
        "dispatch_worker_instance_id",
        "m4_execution_id",
        "dispatched_at",
    ):
        hist = state.attrs[write_once_attr].history
        if hist.has_changes():
            old_val = hist.deleted[0] if hist.deleted else None
            new_val = getattr(target, write_once_attr)
            if old_val is not None and new_val != old_val:
                raise InvestigationImmutabilityError(
                    f"Write-once field '{write_once_attr}' on attempt '{target.attempt_id}' "
                    "cannot be overwritten or cleared once set."
                )

    if old_status == AttemptStatus.PLANNED.value and new_status == AttemptStatus.DISPATCHED.value:
        if (
            target.dispatch_worker_instance_id is None
            or target.dispatched_at is None
            or target.completed_at is not None
            or target.error_code is not None
            or target.error_message is not None
        ):
            raise InvestigationImmutabilityError(
                "PLANNED -> DISPATCHED requires dispatch_worker_instance_id and dispatched_at with completion/error fields unset."
            )
        return

    if old_status == AttemptStatus.DISPATCHED.value and new_status == AttemptStatus.DISPATCHED.value:
        exec_hist = state.attrs["m4_execution_id"].history
        old_exec = exec_hist.deleted[0] if exec_hist.deleted else None
        if not (exec_hist.has_changes() and old_exec is None and target.m4_execution_id is not None):
            raise InvestigationImmutabilityError(
                "DISPATCHED -> DISPATCHED update is allowed solely to bind m4_execution_id once."
            )
        if (
            target.completed_at is not None
            or target.error_code is not None
            or target.error_message is not None
        ):
            raise InvestigationImmutabilityError(
                "Binding m4_execution_id on DISPATCHED attempt cannot populate terminal fields."
            )
        return

    if old_status == AttemptStatus.DISPATCHED.value and new_status == AttemptStatus.SUCCEEDED.value:
        if (
            target.m4_execution_id is None
            or target.completed_at is None
            or target.error_code is not None
            or target.error_message is not None
        ):
            raise InvestigationImmutabilityError(
                "DISPATCHED -> SUCCEEDED requires m4_execution_id and completed_at with error fields unset."
            )
        return

    if old_status == AttemptStatus.DISPATCHED.value and new_status in (
        AttemptStatus.FAILED.value,
        AttemptStatus.UNRESOLVED_ORPHANED.value,
    ):
        if (
            target.completed_at is None
            or target.error_code is None
            or target.error_message is None
        ):
            raise InvestigationImmutabilityError(
                f"DISPATCHED -> {new_status} requires completed_at, error_code, and error_message."
            )
        return

    raise InvestigationImmutabilityError(
        f"Invalid InvestigationStepAttempt transition: '{old_status}' -> '{new_status}'."
    )


def _validate_investigation_orm_update(target: Investigation) -> None:
    state = inspect(target)
    status_hist = state.attrs["status"].history
    old_status = status_hist.deleted[0] if status_hist.deleted else target.status
    if old_status in _TERMINAL_INVESTIGATION_VALUES:
        raise InvestigationImmutabilityError(
            f"Terminal Investigation '{target.investigation_id}' ({old_status}) is immutable."
        )
    for attr_name in _INVESTIGATION_IMMUTABLE_SNAPSHOT_ATTRS:
        if state.attrs[attr_name].history.has_changes():
            raise InvestigationImmutabilityError(
                f"Investigation snapshot field '{attr_name}' is immutable after creation."
            )


def _validate_step_orm_update(target: InvestigationStep) -> None:
    state = inspect(target)
    status_hist = state.attrs["status"].history
    old_status = status_hist.deleted[0] if status_hist.deleted else target.status
    if old_status in _TERMINAL_STEP_VALUES:
        raise InvestigationImmutabilityError(
            f"Terminal InvestigationStep '{target.step_id}' ({old_status}) is immutable."
        )
    for attr_name in _STEP_IMMUTABLE_SNAPSHOT_ATTRS:
        if state.attrs[attr_name].history.has_changes():
            raise InvestigationImmutabilityError(
                f"InvestigationStep snapshot field '{attr_name}' is immutable after creation."
            )


@event.listens_for(Session, "before_flush")
def _guard_investigation_orm_mutations(
    session: Session, _flush_context: Any, _instances: Any
) -> None:
    for obj in session.new:
        if isinstance(obj, InvestigationStepAttempt):
            _validate_attempt_orm_insert(obj)

    for obj in session.deleted:
        if isinstance(
            obj,
            (
                Investigation,
                InvestigationStep,
                InvestigationStepAttempt,
                *_APPEND_ONLY_INVESTIGATION_MODELS,
            ),
        ):
            raise InvestigationImmutabilityError(
                f"Deleting {type(obj).__name__} records is forbidden."
            )

    for obj in session.dirty:
        if not session.is_modified(obj, include_collections=False):
            continue
        if isinstance(obj, InvestigationStepAttempt):
            _validate_attempt_orm_update(obj)
        elif isinstance(obj, Investigation):
            _validate_investigation_orm_update(obj)
        elif isinstance(obj, InvestigationStep):
            _validate_step_orm_update(obj)
        elif isinstance(obj, _APPEND_ONLY_INVESTIGATION_MODELS):
            raise InvestigationImmutabilityError(
                f"Append-only violation: updating {type(obj).__name__} is forbidden."
            )


@event.listens_for(InvestigationStepAttempt, "before_insert")
def _enforce_attempt_insert_planned(
    _mapper: Any, _conn: Any, target: InvestigationStepAttempt
) -> None:
    _validate_attempt_orm_insert(target)


@event.listens_for(InvestigationStepAttempt, "before_update")
def _enforce_attempt_update_guards(
    _mapper: Any, _conn: Any, target: InvestigationStepAttempt
) -> None:
    _validate_attempt_orm_update(target)


@event.listens_for(InvestigationStepAttempt, "before_delete")
def _forbid_attempt_delete(
    _mapper: Any, _conn: Any, _target: InvestigationStepAttempt
) -> None:
    raise InvestigationImmutabilityError(
        "Deleting InvestigationStepAttempt records is forbidden."
    )


@event.listens_for(Investigation, "before_update")
def _enforce_investigation_update_guards(
    _mapper: Any, _conn: Any, target: Investigation
) -> None:
    _validate_investigation_orm_update(target)


@event.listens_for(Investigation, "before_delete")
def _forbid_investigation_delete(_mapper: Any, _conn: Any, _target: Investigation) -> None:
    raise InvestigationImmutabilityError("Deleting Investigation records is forbidden.")


@event.listens_for(InvestigationStep, "before_update")
def _enforce_step_update_guards(
    _mapper: Any, _conn: Any, target: InvestigationStep
) -> None:
    _validate_step_orm_update(target)


@event.listens_for(InvestigationStep, "before_delete")
def _forbid_step_delete(_mapper: Any, _conn: Any, _target: InvestigationStep) -> None:
    raise InvestigationImmutabilityError("Deleting InvestigationStep records is forbidden.")


def _forbid_append_only_update(_mapper: Any, _conn: Any, target: Any) -> None:
    raise InvestigationImmutabilityError(
        f"Append-only violation: updating {type(target).__name__} is forbidden."
    )


def _forbid_append_only_delete(_mapper: Any, _conn: Any, target: Any) -> None:
    raise InvestigationImmutabilityError(
        f"Append-only violation: deleting {type(target).__name__} is forbidden."
    )


for _append_only_model in _APPEND_ONLY_INVESTIGATION_MODELS:
    event.listen(_append_only_model, "before_update", _forbid_append_only_update)
    event.listen(_append_only_model, "before_delete", _forbid_append_only_delete)
