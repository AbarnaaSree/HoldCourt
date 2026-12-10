"""Tests enforcing investigation_step_attempts lifecycle, write-once fields, and append-only audit tables."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database.session import (  # noqa: E402
    create_db_engine,
    create_session_factory,
    init_db,
)
from app.investigation.exceptions import InvestigationImmutabilityError  # noqa: E402
from app.investigation.models import (  # noqa: E402
    InvestigationEvidence,
    InvestigationFinding,
    InvestigationRecoveryEvent,
    InvestigationReport,
    InvestigationStepAttempt,
)
from app.investigation.service import (  # noqa: E402
    InvestigationService,
    register_investigation_capabilities,
)
from app.ledger.service import LedgerService  # noqa: E402
from app.registry.handlers import CapabilityHandlerRegistry  # noqa: E402
from app.registry.permissions import ExecutionPrincipal  # noqa: E402
from app.registry.service import CapabilityExecutionService  # noqa: E402
from app.schemas.investigation import (  # noqa: E402
    AttemptStatus,
    RecoveryDisposition,
    StartInvestigationRequest,
)
from app.schemas.registry import Permission  # noqa: E402
from app.schemas.simulator import SimulationConfig  # noqa: E402
from app.simulator.service import SimulatorService  # noqa: E402


def _principal() -> ExecutionPrincipal:
    return ExecutionPrincipal(
        principal_id="inv-orch-life",
        principal_type="SYSTEM_ORCHESTRATOR",
        permissions=frozenset(
            {
                Permission.READ_TRANSACTION,
                Permission.READ_EVIDENCE,
                Permission.READ_BUYER_HISTORY,
                Permission.READ_CREATOR_HISTORY,
                Permission.ANALYZE_DELIVERY,
                Permission.ANALYZE_REFUNDS,
                Permission.PROPOSE_DECISION,
                Permission.ANALYZE_RISK,
            }
        ),
        issued_by="test-harness",
    )


def _setup(tmp_path: Path):
    db_url = f"sqlite:///{tmp_path / 'm5_lifecycle.db'}"
    engine = create_db_engine(db_url)
    init_db(engine)
    sf = create_session_factory(engine)
    handlers = CapabilityHandlerRegistry()
    register_investigation_capabilities(sf, handlers)
    exec_svc = CapabilityExecutionService(sf, handlers)
    inv_svc = InvestigationService(sf, exec_svc, runtime_instance_id="rt-life-1")
    ledger_svc = LedgerService(sf, high_value_threshold_minor_units=100_000)
    sim_svc = SimulatorService(sf, ledger_service=ledger_svc)
    sim_run = sim_svc.run_simulation(
        SimulationConfig(
            seed=505,
            num_creators=2,
            num_buyers=2,
            products_per_creator=2,
            num_transactions=4,
            start_date=datetime(2026, 9, 1, tzinfo=timezone.utc),
            end_date=datetime(2026, 9, 10, tzinfo=timezone.utc),
        )
    )
    txn = sim_svc.list_transactions_for_run(sim_run.run_id)[0]
    detail = inv_svc.start_investigation(
        StartInvestigationRequest(
            run_id=sim_run.run_id,
            transaction_id=txn.transaction_id,
            idempotency_key="life-1",
        ),
        principal=_principal(),
        execute_immediately=False,
    )
    return sf, inv_svc, detail


def test_attempt_lifecycle_write_once_and_snapshot_guards_orm_and_sqlite(
    tmp_path: Path,
) -> None:
    sf, _, detail = _setup(tmp_path)
    inv_id = detail.investigation.investigation_id
    step = detail.steps[0]
    now = datetime.now(timezone.utc)

    # 1. Cannot insert attempt outside PLANNED or with pre-set dispatch/execution fields
    session = sf()
    try:
        bad = InvestigationStepAttempt(
            attempt_id="att-bad-insert",
            investigation_id=inv_id,
            step_id=step.step_id,
            attempt_number=1,
            idempotency_key=f"m5:{inv_id}:{step.step_id}:att:1",
            input_fingerprint="f" * 64,
            normalized_input_json={"a": 1},
            resolved_agent_id=step.agent_id,
            resolved_capability_id=step.capability_id,
            resolved_capability_version="1.0.0",
            caller_principal_id="inv-orch-life",
            fencing_token=1,
            created_by_runtime_instance_id="rt-life-1",
            dispatch_worker_instance_id="rt-life-1",
            status=AttemptStatus.PLANNED.value,
            created_at=now,
        )
        session.add(bad)
        with pytest.raises(InvestigationImmutabilityError):
            session.flush()
        session.rollback()
    finally:
        session.close()

    # Raw SQL insert bypassing ORM also rejected by SQLite trigger
    session = sf()
    try:
        with pytest.raises(IntegrityError):
            session.execute(
                text(
                    "INSERT INTO investigation_step_attempts "
                    "(attempt_id, investigation_id, step_id, attempt_number, idempotency_key, "
                    "input_fingerprint, normalized_input_json, resolved_agent_id, resolved_capability_id, "
                    "resolved_capability_version, caller_principal_id, fencing_token, "
                    "created_by_runtime_instance_id, status, created_at) "
                    "VALUES ('att-raw-bad', :inv, :stp, 1, 'k1', :fp, '{}', 'a', 'c', '1.0.0', 'p', 1, 'rt', 'DISPATCHED', :now)"
                ),
                {"inv": inv_id, "stp": step.step_id, "fp": "f" * 64, "now": now.isoformat()},
            )
        session.rollback()
    finally:
        session.close()

    # 2. Valid PLANNED -> DISPATCHED -> bind m4_execution_id once -> SUCCEEDED
    session = sf()
    try:
        att = InvestigationStepAttempt(
            attempt_id="att-valid-1",
            investigation_id=inv_id,
            step_id=step.step_id,
            attempt_number=1,
            idempotency_key=f"m5:{inv_id}:{step.step_id}:att:1",
            input_fingerprint="a" * 64,
            normalized_input_json={"a": 1},
            resolved_agent_id=step.agent_id,
            resolved_capability_id=step.capability_id,
            resolved_capability_version="1.0.0",
            caller_principal_id="inv-orch-life",
            fencing_token=1,
            created_by_runtime_instance_id="rt-life-1",
            status=AttemptStatus.PLANNED.value,
            created_at=now,
        )
        session.add(att)
        session.commit()

        # Cannot skip PLANNED -> SUCCEEDED via ORM or SQL
        att.status = AttemptStatus.SUCCEEDED.value
        att.m4_execution_id = "exec-1"
        att.completed_at = now
        with pytest.raises(InvestigationImmutabilityError):
            session.flush()
        session.rollback()

        with pytest.raises(IntegrityError):
            session.execute(
                text(
                    "UPDATE investigation_step_attempts SET status = 'SUCCEEDED', "
                    "m4_execution_id = 'exec-1', completed_at = :now WHERE attempt_id = 'att-valid-1'"
                ),
                {"now": now.isoformat()},
            )
        session.rollback()

        # Transition PLANNED -> DISPATCHED
        att = session.get(InvestigationStepAttempt, "att-valid-1")
        assert att is not None
        att.status = AttemptStatus.DISPATCHED.value
        att.dispatch_worker_instance_id = "rt-dispatch-1"
        att.dispatched_at = now
        session.commit()

        # Cannot overwrite dispatch_worker_instance_id or input_fingerprint via ORM or SQL
        att.dispatch_worker_instance_id = "rt-dispatch-2"
        with pytest.raises(InvestigationImmutabilityError):
            session.flush()
        session.rollback()

        with pytest.raises(IntegrityError):
            session.execute(
                text(
                    "UPDATE investigation_step_attempts "
                    "SET dispatch_worker_instance_id = 'rt-other' WHERE attempt_id = 'att-valid-1'"
                )
            )
        session.rollback()

        with pytest.raises(IntegrityError):
            session.execute(
                text(
                    "UPDATE investigation_step_attempts "
                    "SET input_fingerprint = :fp WHERE attempt_id = 'att-valid-1'"
                ),
                {"fp": "b" * 64},
            )
        session.rollback()

        # Bind m4_execution_id once (NULL -> exec-1)
        att = session.get(InvestigationStepAttempt, "att-valid-1")
        assert att is not None
        att.m4_execution_id = "exec-1"
        session.commit()

        # Overwriting bound m4_execution_id is forbidden (ORM and SQLite trigger)
        att.m4_execution_id = "exec-2"
        with pytest.raises(InvestigationImmutabilityError):
            session.flush()
        session.rollback()

        with pytest.raises(IntegrityError):
            session.execute(
                text(
                    "UPDATE investigation_step_attempts SET m4_execution_id = 'exec-2' "
                    "WHERE attempt_id = 'att-valid-1'"
                )
            )
        session.rollback()

        # Transition DISPATCHED -> SUCCEEDED
        att = session.get(InvestigationStepAttempt, "att-valid-1")
        assert att is not None
        att.status = AttemptStatus.SUCCEEDED.value
        att.completed_at = now
        session.commit()

        # Terminal row is immutable and deletion is forbidden
        att.error_code = "LATE"
        with pytest.raises(InvestigationImmutabilityError):
            session.flush()
        session.rollback()

        with pytest.raises(IntegrityError):
            session.execute(
                text(
                    "UPDATE investigation_step_attempts SET status = 'FAILED', "
                    "error_code = 'X', error_message = 'Y' WHERE attempt_id = 'att-valid-1'"
                )
            )
        session.rollback()

        with pytest.raises(IntegrityError):
            session.execute(
                text("DELETE FROM investigation_step_attempts WHERE attempt_id = 'att-valid-1'")
            )
        session.rollback()
    finally:
        session.close()


def test_append_only_recovery_events_and_audit_tables_forbid_update_and_delete(
    tmp_path: Path,
) -> None:
    sf, inv_svc, detail = _setup(tmp_path)
    completed = inv_svc.run_investigation(
        detail.investigation.investigation_id, principal=_principal()
    )
    inv_id = completed.investigation.investigation_id
    step = completed.steps[0]
    att = completed.attempts[0]
    now = datetime.now(timezone.utc)

    session = sf()
    try:
        rec = InvestigationRecoveryEvent(
            recovery_event_id="rec-append-1",
            investigation_id=inv_id,
            step_id=step.step_id,
            attempt_id=att.attempt_id,
            attempt_number=att.attempt_number,
            m4_execution_id=att.m4_execution_id,
            observed_m4_status="SUCCEEDED",
            observed_m4_started_at=now,
            prior_lease_token=None,
            recovery_runtime_instance_id="rt-life-1",
            disposition=RecoveryDisposition.RECONCILED_M4_SUCCEEDED.value,
            reason="Audit check",
            recorded_at=now,
        )
        session.add(rec)
        session.commit()

        # ORM update & delete forbidden
        rec.reason = "Tampered"
        with pytest.raises(InvestigationImmutabilityError):
            session.flush()
        session.rollback()

        rec = session.get(InvestigationRecoveryEvent, "rec-append-1")
        assert rec is not None
        session.delete(rec)
        with pytest.raises(InvestigationImmutabilityError):
            session.flush()
        session.rollback()

        # Raw SQLite triggers also forbid UPDATE/DELETE on recovery events & reports
        with pytest.raises(IntegrityError):
            session.execute(
                text(
                    "UPDATE investigation_recovery_events SET reason = 'Tampered' "
                    "WHERE recovery_event_id = 'rec-append-1'"
                )
            )
        session.rollback()

        with pytest.raises(IntegrityError):
            session.execute(
                text("DELETE FROM investigation_recovery_events WHERE recovery_event_id = 'rec-append-1'")
            )
        session.rollback()

        with pytest.raises(IntegrityError):
            session.execute(
                text("UPDATE investigation_reports SET risk_score = 0 WHERE investigation_id = :inv"),
                {"inv": inv_id},
            )
        session.rollback()

        with pytest.raises(IntegrityError):
            session.execute(
                text("DELETE FROM investigation_evidence WHERE investigation_id = :inv"),
                {"inv": inv_id},
            )
        session.rollback()

        with pytest.raises(IntegrityError):
            session.execute(
                text("DELETE FROM investigation_findings WHERE investigation_id = :inv"),
                {"inv": inv_id},
            )
        session.rollback()
    finally:
        session.close()
