"""Tests for M5 recovery, M4 CapabilityExecution immutability, runtime identity, and lease fencing."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text, update
from sqlalchemy.exc import IntegrityError

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database.session import (  # noqa: E402
    create_db_engine,
    create_session_factory,
    init_db,
)
from app.investigation.exceptions import (  # noqa: E402
    InvestigationImmutabilityError,
    InvestigationLeaseError,
)
from app.investigation.models import (
    Investigation,
    InvestigationStep,
    InvestigationStepAttempt,
)
from app.investigation.provenance import compute_canonical_sha256  # noqa: E402
from app.investigation.service import (  # noqa: E402
    InvestigationService,
    register_investigation_capabilities,
)
from app.ledger.service import LedgerService  # noqa: E402
from app.registry.handlers import CapabilityHandlerRegistry  # noqa: E402
from app.registry.models import CapabilityExecution  # noqa: E402
from app.registry.permissions import ExecutionPrincipal  # noqa: E402
from app.registry.service import CapabilityExecutionService  # noqa: E402
from app.schemas.investigation import (  # noqa: E402
    AttemptStatus,
    InvestigationStatus,
    RecoveryDisposition,
    StartInvestigationRequest,
    StepStatus,
)
from app.schemas.registry import ExecutionStatus, Permission  # noqa: E402
from app.schemas.simulator import SimulationConfig  # noqa: E402
from app.simulator.service import SimulatorService  # noqa: E402


def _principal() -> ExecutionPrincipal:
    return ExecutionPrincipal(
        principal_id="inv-orch-rec",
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
    db_url = f"sqlite:///{tmp_path / 'm5_recovery.db'}"
    engine = create_db_engine(db_url)
    init_db(engine)
    sf = create_session_factory(engine)
    handlers = CapabilityHandlerRegistry()
    register_investigation_capabilities(sf, handlers)
    exec_svc = CapabilityExecutionService(sf, handlers)
    ledger_svc = LedgerService(sf, high_value_threshold_minor_units=100_000)
    sim_svc = SimulatorService(sf, ledger_service=ledger_svc)
    sim_run = sim_svc.run_simulation(
        SimulationConfig(
            seed=303,
            num_creators=2,
            num_buyers=3,
            products_per_creator=2,
            num_transactions=6,
            start_date=datetime(2026, 7, 1, tzinfo=timezone.utc),
            end_date=datetime(2026, 7, 15, tzinfo=timezone.utc),
        )
    )
    txn = sim_svc.list_transactions_for_run(sim_run.run_id)[0]
    return sf, exec_svc, sim_run, txn


def _snapshot_m4_row(row: CapabilityExecution) -> tuple[Any, ...]:
    return (
        row.execution_id,
        row.status,
        row.started_at,
        row.completed_at,
        row.duration_ms,
        row.output_payload_json,
        row.error_code,
        row.error_message,
        row.idempotency_key,
        row.request_fingerprint,
    )


def _insert_m4_execution_raw(
    session,
    *,
    execution_id: str,
    agent_id: str,
    capability_id: str,
    capability_version: str,
    handler_key: str,
    input_payload: dict[str, Any],
    idempotency_key: str,
    principal: ExecutionPrincipal,
    status: ExecutionStatus,
    started_at: datetime,
    output_payload: dict[str, Any] | None = None,
) -> None:
    """Create a real M4 PENDING -> RUNNING (and optionally SUCCEEDED) row respecting M4 triggers."""
    from app.registry.repository import RegistryRepository

    repo = RegistryRepository()
    fp = compute_canonical_sha256(
        {
            "caller_principal_id": principal.principal_id,
            "caller_principal_type": principal.principal_type,
            "caller_issued_by": principal.issued_by,
            "agent_id": agent_id,
            "agent_version": "1.0.0",
            "capability_id": capability_id,
            "capability_version": capability_version,
            "handler_key": handler_key,
            "handler_version": "1.0.0",
            "input_payload": input_payload,
        }
    )
    rec = CapabilityExecution(
        execution_id=execution_id,
        agent_id=agent_id,
        agent_version="1.0.0",
        capability_id=capability_id,
        capability_version=capability_version,
        handler_key=handler_key,
        handler_version="1.0.0",
        input_payload_json=input_payload,
        output_payload_json=None,
        status=ExecutionStatus.PENDING.value,
        started_at=None,
        completed_at=None,
        duration_ms=None,
        error_code=None,
        error_message=None,
        correlation_id="corr-rec",
        idempotency_key=idempotency_key,
        request_fingerprint=fp,
        caller_principal_id=principal.principal_id,
        caller_principal_type=principal.principal_type,
        caller_issued_by=principal.issued_by,
        granted_permissions_json=sorted(p.value for p in principal.permissions),
        required_permissions_json=[],
        created_at=started_at - timedelta(seconds=1),
    )
    repo.add_execution(session, rec)
    session.flush()
    assert repo.transition_pending_to_running(session, execution_id, started_at=started_at)
    if status == ExecutionStatus.SUCCEEDED:
        assert repo.transition_running_to_succeeded(
            session,
            execution_id,
            output_payload_json=output_payload or {},
            completed_at=started_at + timedelta(milliseconds=25),
            duration_ms=25,
        )


def test_running_m4_execution_defers_recovery_without_mutating_m4(tmp_path: Path) -> None:
    """Even after timeout_seconds & lease expiry, unverified runtime death defers and never mutates M4."""
    sf, exec_svc, sim_run, txn = _setup(tmp_path)
    principal = _principal()
    svc_a = InvestigationService(sf, exec_svc, runtime_instance_id="rt-worker-a")
    detail = svc_a.start_investigation(
        StartInvestigationRequest(
            run_id=sim_run.run_id,
            transaction_id=txn.transaction_id,
            idempotency_key="rec-defer-1",
        ),
        principal=principal,
        execute_immediately=False,
    )
    inv_id = detail.investigation.investigation_id
    step1 = detail.steps[0]
    idem_key = f"m5:{inv_id}:{step1.step_id}:att:1"
    step_input = {
        "run_id": sim_run.run_id,
        "transaction_id": txn.transaction_id,
        "query_limit": 200,
    }
    input_fp = compute_canonical_sha256(
        {
            "caller_principal_id": principal.principal_id,
            "agent_id": step1.agent_id,
            "capability_id": step1.capability_id,
            "capability_version": step1.capability_version,
            "input_payload": step_input,
        }
    )

    old_time = datetime.now(timezone.utc) - timedelta(minutes=10)
    session = sf()
    try:
        _insert_m4_execution_raw(
            session,
            execution_id="exec-running-old",
            agent_id=step1.agent_id,
            capability_id=step1.capability_id,
            capability_version=step1.capability_version or "1.0.0",
            handler_key="m5_buyer_velocity_analysis",
            input_payload=step_input,
            idempotency_key=idem_key,
            principal=principal,
            status=ExecutionStatus.RUNNING,
            started_at=old_time,
        )
        attempt = InvestigationStepAttempt(
            attempt_id="att-running-1",
            investigation_id=inv_id,
            step_id=step1.step_id,
            attempt_number=1,
            idempotency_key=idem_key,
            input_fingerprint=input_fp,
            normalized_input_json=step_input,
            resolved_agent_id=step1.agent_id,
            resolved_capability_id=step1.capability_id,
            resolved_capability_version=step1.capability_version or "1.0.0",
            caller_principal_id=principal.principal_id,
            fencing_token=1,
            created_by_runtime_instance_id="rt-worker-a",
            dispatch_worker_instance_id=None,
            m4_execution_id=None,
            status=AttemptStatus.PLANNED.value,
            created_at=old_time,
        )
        session.add(attempt)
        session.flush()
        session.execute(
            update(InvestigationStepAttempt)
            .where(InvestigationStepAttempt.attempt_id == "att-running-1")
            .values(
                status=AttemptStatus.DISPATCHED.value,
                dispatch_worker_instance_id="rt-worker-a",
                dispatched_at=old_time,
                m4_execution_id="exec-running-old",
            )
        )
        session.execute(
            update(InvestigationStep)
            .where(InvestigationStep.step_id == step1.step_id)
            .values(
                status=StepStatus.RUNNING.value,
                fencing_token=1,
                attempt_count=1,
                lease_owner="rt-worker-a",
                lease_token="old-lease",
                lease_expires_at=old_time + timedelta(seconds=30),
            )
        )
        session.commit()
        m4_before = _snapshot_m4_row(
            session.get(CapabilityExecution, "exec-running-old")  # type: ignore[arg-type]
        )
    finally:
        session.close()

    # Different runtime ID WITHOUT verified exit must STILL defer (no assumption of worker death)
    svc_b = InvestigationService(sf, exec_svc, runtime_instance_id="rt-worker-b")
    recovered = svc_b.recover_investigation(inv_id, principal=principal)

    assert recovered.investigation.status == InvestigationStatus.AWAITING_RECOVERY
    rec_step1 = next(s for s in recovered.steps if s.step_id == step1.step_id)
    assert rec_step1.status == StepStatus.AWAITING_RECOVERY
    step1_attempts = [a for a in recovered.attempts if a.step_id == step1.step_id]
    assert len(step1_attempts) == 1
    assert step1_attempts[0].status == AttemptStatus.DISPATCHED
    assert any(
        e.disposition == RecoveryDisposition.DEFERRED_UNRESOLVED_EXECUTION
        for e in recovered.recovery_events
    )

    session = sf()
    try:
        m4_after = _snapshot_m4_row(
            session.get(CapabilityExecution, "exec-running-old")  # type: ignore[arg-type]
        )
        assert m4_after == m4_before
    finally:
        session.close()

    # When prior runtime termination IS independently verified, M5 supersedes ONLY M5 attempt and retries
    svc_c = InvestigationService(
        sf,
        exec_svc,
        runtime_instance_id="rt-worker-c",
        confirmed_exited_runtime_ids=("rt-worker-a",),
    )
    completed = svc_c.recover_investigation(inv_id, principal=principal)
    assert completed.investigation.status == InvestigationStatus.COMPLETED
    step1_attempts_after = [a for a in completed.attempts if a.step_id == step1.step_id]
    assert len(step1_attempts_after) == 2
    assert step1_attempts_after[0].status == AttemptStatus.UNRESOLVED_ORPHANED
    assert step1_attempts_after[0].idempotency_key == f"m5:{inv_id}:{step1.step_id}:att:1"
    assert step1_attempts_after[1].status == AttemptStatus.SUCCEEDED
    assert step1_attempts_after[1].idempotency_key == f"m5:{inv_id}:{step1.step_id}:att:2"
    assert step1_attempts_after[1].dispatch_worker_instance_id == "rt-worker-c"
    assert any(
        e.disposition == RecoveryDisposition.SUPERSEDED_VERIFIED_DEAD_RUNTIME
        for e in completed.recovery_events
    )

    # Original M4 RUNNING execution record STILL untouched
    session = sf()
    try:
        m4_final = _snapshot_m4_row(
            session.get(CapabilityExecution, "exec-running-old")  # type: ignore[arg-type]
        )
        assert m4_final == m4_before
    finally:
        session.close()


def test_reconciles_completed_m4_execution_without_reexecuting_and_reuses_planned_attempt(
    tmp_path: Path,
) -> None:
    sf, exec_svc, sim_run, txn = _setup(tmp_path)
    principal = _principal()
    svc_a = InvestigationService(sf, exec_svc, runtime_instance_id="rt-creator")
    detail = svc_a.start_investigation(
        StartInvestigationRequest(
            run_id=sim_run.run_id,
            transaction_id=txn.transaction_id,
            idempotency_key="rec-reuse-planned",
        ),
        principal=principal,
        execute_immediately=False,
    )
    inv_id = detail.investigation.investigation_id
    step1 = detail.steps[0]
    step2 = detail.steps[1]
    now = datetime.now(timezone.utc)

    # Step 1: PLANNED attempt with an already-SUCCEEDED M4 row matching its idempotency_key
    s1_key = f"m5:{inv_id}:{step1.step_id}:att:1"
    s1_in = {"run_id": sim_run.run_id, "transaction_id": txn.transaction_id, "query_limit": 200}
    s1_fp = compute_canonical_sha256(
        {
            "caller_principal_id": principal.principal_id,
            "agent_id": step1.agent_id,
            "capability_id": step1.capability_id,
            "capability_version": step1.capability_version,
            "input_payload": s1_in,
        }
    )
    s1_out = {
        "run_id": sim_run.run_id,
        "transaction_id": txn.transaction_id,
        "buyer_id": txn.buyer_id,
        "buyer_account_age_minutes": 100,
        "total_buyer_attempts": 1,
        "failed_buyer_attempts": 0,
        "attempts_in_window": 1,
        "failed_in_window": 0,
        "coverage": {
            "records_examined": 1,
            "total_available": 1,
            "query_limit": 200,
            "truncated": False,
        },
        "findings": [],
        "evidence_items": [
            {
                "source_table": "sim_transactions",
                "source_record_id": txn.transaction_id,
                "summary": "Pre-completed M4 output reused",
                "attributes": {},
            }
        ],
        "summary": "Pre-completed M4 output reused.",
    }

    # Step 2: PLANNED attempt where M4 has NOT run yet
    s2_key = f"m5:{inv_id}:{step2.step_id}:att:1"
    s2_in = {"run_id": sim_run.run_id, "transaction_id": txn.transaction_id, "query_limit": 200}
    s2_fp = compute_canonical_sha256(
        {
            "caller_principal_id": principal.principal_id,
            "agent_id": step2.agent_id,
            "capability_id": step2.capability_id,
            "capability_version": step2.capability_version,
            "input_payload": s2_in,
        }
    )

    session = sf()
    try:
        _insert_m4_execution_raw(
            session,
            execution_id="exec-pre-succeeded-1",
            agent_id=step1.agent_id,
            capability_id=step1.capability_id,
            capability_version=step1.capability_version or "1.0.0",
            handler_key="m5_buyer_velocity_analysis",
            input_payload=s1_in,
            idempotency_key=s1_key,
            principal=principal,
            status=ExecutionStatus.SUCCEEDED,
            started_at=now - timedelta(seconds=5),
            output_payload=s1_out,
        )
        session.add(
            InvestigationStepAttempt(
                attempt_id="att-planned-1",
                investigation_id=inv_id,
                step_id=step1.step_id,
                attempt_number=1,
                idempotency_key=s1_key,
                input_fingerprint=s1_fp,
                normalized_input_json=s1_in,
                resolved_agent_id=step1.agent_id,
                resolved_capability_id=step1.capability_id,
                resolved_capability_version=step1.capability_version or "1.0.0",
                caller_principal_id=principal.principal_id,
                fencing_token=1,
                created_by_runtime_instance_id="rt-creator",
                status=AttemptStatus.PLANNED.value,
                created_at=now,
            )
        )
        session.add(
            InvestigationStepAttempt(
                attempt_id="att-planned-2",
                investigation_id=inv_id,
                step_id=step2.step_id,
                attempt_number=1,
                idempotency_key=s2_key,
                input_fingerprint=s2_fp,
                normalized_input_json=s2_in,
                resolved_agent_id=step2.agent_id,
                resolved_capability_id=step2.capability_id,
                resolved_capability_version=step2.capability_version or "1.0.0",
                caller_principal_id=principal.principal_id,
                fencing_token=1,
                created_by_runtime_instance_id="rt-creator",
                status=AttemptStatus.PLANNED.value,
                created_at=now,
            )
        )
        session.commit()
    finally:
        session.close()

    svc_b = InvestigationService(sf, exec_svc, runtime_instance_id="rt-dispatcher")
    recovered = svc_b.recover_investigation(inv_id, principal=principal)
    assert recovered.investigation.status == InvestigationStatus.COMPLETED

    a1 = next(a for a in recovered.attempts if a.attempt_id == "att-planned-1")
    assert a1.created_by_runtime_instance_id == "rt-creator"
    assert a1.dispatch_worker_instance_id == "rt-dispatcher"
    assert a1.m4_execution_id == "exec-pre-succeeded-1"
    assert a1.idempotency_key == s1_key
    assert a1.status == AttemptStatus.SUCCEEDED

    a2 = next(a for a in recovered.attempts if a.attempt_id == "att-planned-2")
    assert a2.created_by_runtime_instance_id == "rt-creator"
    assert a2.dispatch_worker_instance_id == "rt-dispatcher"
    assert a2.idempotency_key == s2_key
    assert a2.status == AttemptStatus.SUCCEEDED
    assert any(
        e.disposition == RecoveryDisposition.RECONCILED_M4_SUCCEEDED
        for e in recovered.recovery_events
    )
    assert any(
        e.disposition == RecoveryDisposition.REUSED_PLANNED_ATTEMPT
        for e in recovered.recovery_events
    )


def test_active_unexpired_lease_blocks_concurrent_worker(tmp_path: Path) -> None:
    sf, exec_svc, sim_run, txn = _setup(tmp_path)
    principal = _principal()
    svc_a = InvestigationService(sf, exec_svc, runtime_instance_id="rt-owner")
    detail = svc_a.start_investigation(
        StartInvestigationRequest(
            run_id=sim_run.run_id,
            transaction_id=txn.transaction_id,
            idempotency_key="lease-fence-1",
        ),
        principal=principal,
        execute_immediately=False,
    )
    step1 = detail.steps[0]
    future_exp = datetime.now(timezone.utc) + timedelta(minutes=5)
    session = sf()
    try:
        session.execute(
            update(InvestigationStep)
            .where(InvestigationStep.step_id == step1.step_id)
            .values(
                status=StepStatus.RUNNING.value,
                fencing_token=1,
                lease_owner="rt-owner",
                lease_token="active-lease",
                lease_expires_at=future_exp,
            )
        )
        session.commit()
    finally:
        session.close()

    svc_b = InvestigationService(sf, exec_svc, runtime_instance_id="rt-stale")
    with pytest.raises(InvestigationLeaseError):
        svc_b.run_investigation(detail.investigation.investigation_id, principal=principal)


def test_bounded_retry_exhaustion_produces_indeterminate_investigation(
    tmp_path: Path,
) -> None:
    db_url = f"sqlite:///{tmp_path / 'm5_retry_exhaust.db'}"
    engine = create_db_engine(db_url)
    init_db(engine)
    sf = create_session_factory(engine)
    handlers = CapabilityHandlerRegistry()
    register_investigation_capabilities(sf, handlers)

    class _AlwaysFailVelocityHandler:
        handler_key = "always_fail_velocity"
        handler_version = "1.0.0"
        input_model = None
        output_model = None

        def execute(self, validated_input: dict[str, Any], context: Any) -> dict[str, Any]:
            raise RuntimeError("Transient failure in deterministic test handler")

    handlers.register(
        "buyer_velocity_analysis",
        "1.0.0",
        _AlwaysFailVelocityHandler(),
        replace=True,
    )
    exec_svc = CapabilityExecutionService(sf, handlers)
    inv_svc = InvestigationService(sf, exec_svc, runtime_instance_id="rt-retry")
    ledger_svc = LedgerService(sf, high_value_threshold_minor_units=100_000)
    sim_svc = SimulatorService(sf, ledger_service=ledger_svc)
    sim_run = sim_svc.run_simulation(
        SimulationConfig(
            seed=606,
            num_creators=1,
            num_buyers=2,
            products_per_creator=1,
            num_transactions=3,
            start_date=datetime(2026, 7, 1, tzinfo=timezone.utc),
            end_date=datetime(2026, 7, 10, tzinfo=timezone.utc),
        )
    )
    txn = sim_svc.list_transactions_for_run(sim_run.run_id)[0]
    detail = inv_svc.start_investigation(
        StartInvestigationRequest(
            run_id=sim_run.run_id,
            transaction_id=txn.transaction_id,
            max_step_attempts=2,
            idempotency_key="retry-exhaust-1",
        ),
        principal=_principal(),
    )

    assert detail.investigation.status == InvestigationStatus.INDETERMINATE
    assert detail.report is not None
    assert detail.report.is_indeterminate is True
    step1 = next(s for s in detail.steps if s.step_order == 1)
    assert step1.status == StepStatus.FAILED
    step1_attempts = [a for a in detail.attempts if a.step_id == step1.step_id]
    assert len(step1_attempts) == 2
    assert all(a.status == AttemptStatus.FAILED for a in step1_attempts)
    assert step1_attempts[0].idempotency_key.endswith(":att:1")
    assert step1_attempts[1].idempotency_key.endswith(":att:2")
    assert any(
        e.disposition == RecoveryDisposition.ATTEMPT_RETRY_LIMIT_EXCEEDED
        for e in detail.recovery_events
    )

def test_runtime_identity_dispatch_and_recovery(tmp_path: Path) -> None:
    """Verify Runtime A creates PLANNED attempt, Runtime B dispatches it, and recovery identifies Runtime B as dispatching runtime."""
    db_url = f"sqlite:///{tmp_path / 'm5_runtime_id.db'}"
    engine = create_db_engine(db_url)
    init_db(engine)
    sf = create_session_factory(engine)
    handlers = CapabilityHandlerRegistry()
    register_investigation_capabilities(sf, handlers)
    exec_svc = CapabilityExecutionService(sf, handlers)
    ledger_svc = LedgerService(sf, high_value_threshold_minor_units=100_000)
    sim_svc = SimulatorService(sf, ledger_service=ledger_svc)

    sim_run = sim_svc.run_simulation(
        SimulationConfig(
            seed=111,
            num_creators=1,
            num_buyers=2,
            products_per_creator=1,
            num_transactions=2,
            start_date=datetime(2026, 8, 1, tzinfo=timezone.utc),
            end_date=datetime(2026, 8, 10, tzinfo=timezone.utc),
        )
    )
    txn = sim_svc.list_transactions_for_run(sim_run.run_id)[0]
    principal = _principal()

    # --- 1. Runtime A creates the investigation (no attempt yet) ---
    svc_a = InvestigationService(sf, exec_svc, runtime_instance_id="rt-runtime-a")
    detail = svc_a.start_investigation(
        StartInvestigationRequest(
            run_id=sim_run.run_id,
            transaction_id=txn.transaction_id,
            idempotency_key="runtime-id-test-1",
        ),
        principal=principal,
        execute_immediately=False,
    )
    inv_id = detail.investigation.investigation_id
    step = detail.steps[0]

    # --- 2. Verify the investigation's creator is Runtime A ---
    session = sf()
    try:
        inv = session.get(Investigation, inv_id)
        assert inv is not None
        assert inv.created_by_runtime_instance_id == "rt-runtime-a"
    finally:
        session.close()

    # --- 3 & 4. Simulate the crash window: persist a valid PLANNED attempt ---
    #    using the same schema, fingerprint, normalized input, idempotency-key
    #    format, fencing token, and required fields as the M5 service.
    step_input = {
        "run_id": sim_run.run_id,
        "transaction_id": txn.transaction_id,
        "query_limit": 200,
    }
    cap_version = step.capability_version or "1.0.0"
    idem_key = f"m5:{inv_id}:{step.step_id}:att:1"
    input_fp = compute_canonical_sha256(
        {
            "caller_principal_id": principal.principal_id,
            "agent_id": step.agent_id,
            "capability_id": step.capability_id,
            "capability_version": cap_version,
            "input_payload": step_input,
        }
    )
    old_time = datetime.now(timezone.utc) - timedelta(minutes=5)

    # M4 row that is still RUNNING and keyed by the attempt's idempotency key.
    # Recovery will bind it to the attempt but must not mutate it, leaving the
    # attempt DISPATCHED and deferred (prior runtime not verified exited).
    m4_exec_id = "exec-m5-runtime-id-1"
    session = sf()
    try:
        _insert_m4_execution_raw(
            session,
            execution_id=m4_exec_id,
            agent_id=step.agent_id,
            capability_id=step.capability_id,
            capability_version=cap_version,
            handler_key="m5_buyer_velocity_analysis",
            input_payload=step_input,
            idempotency_key=idem_key,
            principal=principal,
            status=ExecutionStatus.RUNNING,
            started_at=old_time,
        )
        attempt = InvestigationStepAttempt(
            attempt_id="att-m5-runtime-id-1",
            investigation_id=inv_id,
            step_id=step.step_id,
            attempt_number=1,
            idempotency_key=idem_key,
            input_fingerprint=input_fp,
            normalized_input_json=step_input,
            resolved_agent_id=step.agent_id,
            resolved_capability_id=step.capability_id,
            resolved_capability_version=cap_version,
            caller_principal_id=principal.principal_id,
            fencing_token=1,
            created_by_runtime_instance_id="rt-runtime-a",
            dispatch_worker_instance_id=None,
            m4_execution_id=None,
            status=AttemptStatus.PLANNED.value,
            created_at=old_time,
        )
        session.add(attempt)
        session.commit()
        m4_before = _snapshot_m4_row(
            session.get(CapabilityExecution, m4_exec_id)  # type: ignore[arg-type]
        )
    finally:
        session.close()

    # --- 5. PLANNED attempt committed before invoking Runtime B ---

    # --- 6. Runtime B calls recover_investigation() ---
    svc_b = InvestigationService(sf, exec_svc, runtime_instance_id="rt-runtime-b")
    recovered = svc_b.recover_investigation(inv_id, principal=principal)

    assert recovered.investigation.status == InvestigationStatus.AWAITING_RECOVERY
    rec_step = next(s for s in recovered.steps if s.step_id == step.step_id)
    assert rec_step.status == StepStatus.AWAITING_RECOVERY
    rec_attempts = [a for a in recovered.attempts if a.step_id == step.step_id]
    assert len(rec_attempts) == 1

    # --- 7. Same attempt ID & idempotency key retained; DISPATCHED; ---
    #    creator remains Runtime A; dispatch worker becomes Runtime B ---
    rec_attempt = rec_attempts[0]
    assert rec_attempt.attempt_id == "att-m5-runtime-id-1"
    assert rec_attempt.idempotency_key == idem_key
    assert rec_attempt.status == AttemptStatus.DISPATCHED
    assert rec_attempt.created_by_runtime_instance_id == "rt-runtime-a"
    assert rec_attempt.dispatch_worker_instance_id == "rt-runtime-b"
    assert any(
        e.disposition == RecoveryDisposition.DEFERRED_UNRESOLVED_EXECUTION
        for e in recovered.recovery_events
    )

    session = sf()
    try:
        db_attempt = session.get(InvestigationStepAttempt, rec_attempt.attempt_id)
        assert db_attempt is not None
        assert db_attempt.attempt_id == "att-m5-runtime-id-1"
        assert db_attempt.idempotency_key == idem_key
        assert db_attempt.status == AttemptStatus.DISPATCHED
        assert db_attempt.dispatch_worker_instance_id == "rt-runtime-b"
        assert db_attempt.created_by_runtime_instance_id == "rt-runtime-a"
        assert db_attempt.attempt_number == 1
        assert db_attempt.input_fingerprint is not None
        assert db_attempt.m4_execution_id == m4_exec_id
    finally:
        session.close()

    # --- 10. Snapshot relevant M4 execution rows before and after recovery ---
    session = sf()
    try:
        m4_after = _snapshot_m4_row(
            session.get(CapabilityExecution, m4_exec_id)  # type: ignore[arg-type]
        )
        assert m4_after == m4_before
    finally:
        session.close()

    # --- 9. ORM immutability: cannot overwrite dispatch runtime or clear m4 id ---
    session = sf()
    try:
        attempt = session.get(InvestigationStepAttempt, rec_attempt.attempt_id)
        attempt.dispatch_worker_instance_id = "rt-stale-try"
        try:
            session.flush()
            assert False, "Expected InvestigationImmutabilityError"
        except InvestigationImmutabilityError:
            pass
        session.rollback()

        attempt.m4_execution_id = None
        try:
            session.flush()
            assert False, "Expected InvestigationImmutabilityError"
        except InvestigationImmutabilityError:
            pass
        session.rollback()
    finally:
        session.close()

    # --- 9. SQLite trigger: raw UPDATE of dispatch_worker_instance_id rejected ---
    session = sf()
    try:
        with pytest.raises(IntegrityError):
            session.execute(
                text(
                    "UPDATE investigation_step_attempts SET dispatch_worker_instance_id = 'rt-sqlite-hack' WHERE attempt_id = :aid"
                ),
                {"aid": rec_attempt.attempt_id},
            )
        session.rollback()
    finally:
        session.close()

    # --- 8. Subsequent recovery does not change the dispatch runtime ---
    recovered2 = svc_b.recover_investigation(inv_id, principal=principal)
    session = sf()
    try:
        db_attempt2 = session.get(InvestigationStepAttempt, rec_attempt.attempt_id)
        assert db_attempt2 is not None
        assert db_attempt2.attempt_id == "att-m5-runtime-id-1"
        assert db_attempt2.idempotency_key == idem_key
        assert db_attempt2.status == AttemptStatus.DISPATCHED
        assert db_attempt2.dispatch_worker_instance_id == "rt-runtime-b"
        assert db_attempt2.created_by_runtime_instance_id == "rt-runtime-a"
    finally:
        session.close()
