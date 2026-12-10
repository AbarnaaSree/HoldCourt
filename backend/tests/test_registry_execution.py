"""Tests for execution lifecycle, cooperative timeout, concurrency races, idempotency, and M3 integration."""

from __future__ import annotations

import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database.session import (  # noqa: E402
    create_db_engine,
    create_session_factory,
    init_db,
)
from app.ledger.service import LedgerService  # noqa: E402
from app.registry.exceptions import (  # noqa: E402
    CapabilityExecutionFailedError,
    CapabilityTimeoutError,
    ExecutionAlreadyTerminalError,
    ExecutionIdempotencyConflictError,
    ExecutionIdempotencyTerminalError,
    ExecutionInProgressError,
    ExecutionPersistenceError,
    PermissionDeniedError,
)
from app.registry.handlers import (  # noqa: E402
    CapabilityHandlerRegistry,
    CooperativeSleepHandler,
    EchoAnalysisHandler,
    ExecutionContext,
    M3ReferenceInspectorHandler,
)
from app.registry.permissions import ExecutionPrincipal  # noqa: E402
from app.registry.service import (  # noqa: E402
    AgentRegistryService,
    CapabilityExecutionService,
    CapabilityRegistryService,
)
from app.schemas.registry import (  # noqa: E402
    AssociateAgentCapabilityRequest,
    CapabilityExecutionRequest,
    ExecutionStatus,
    M3TransactionReferenceInput,
    M3TransactionReferenceOutput,
    Permission,
    RegisterAgentRequest,
    RegisterCapabilityRequest,
)
from app.simulator.service import SimulatorService  # noqa: E402

ANY_IN = {
    "type": "object",
    "properties": {"value": {"type": "string"}},
    "required": ["value"],
    "additionalProperties": False,
}
ECHO_OUT = {
    "type": "object",
    "properties": {
        "capability_id": {"type": "string"},
        "capability_version": {"type": "string"},
        "correlation_id": {"type": "string"},
        "echo": {"type": "object"},
    },
    "required": ["capability_id", "capability_version", "correlation_id", "echo"],
    "additionalProperties": False,
}
DONE_OUT = {
    "type": "object",
    "properties": {"completed": {"type": "boolean"}},
    "required": ["completed"],
    "additionalProperties": False,
}


class _FailingHandler:
    handler_key = "failing_handler"
    handler_version = "1.0.0"
    input_model = None
    output_model = None

    def execute(
        self, validated_input: dict[str, Any], context: ExecutionContext
    ) -> dict[str, Any]:
        raise RuntimeError(r"Secret failure at C:\Users\demo\secret.py")


class _BarrierHandler:
    handler_key = "barrier_handler"
    handler_version = "1.0.0"
    input_model = None
    output_model = None

    def __init__(self) -> None:
        self.calls = 0
        self.entered = threading.Event()
        self.release = threading.Event()

    def execute(
        self, validated_input: dict[str, Any], context: ExecutionContext
    ) -> dict[str, Any]:
        self.calls += 1
        self.entered.set()
        self.release.wait(timeout=5.0)
        return {"completed": True}


def _principal(pid: str = "orch-1") -> ExecutionPrincipal:
    return ExecutionPrincipal(
        principal_id=pid,
        principal_type="SYSTEM_ORCHESTRATOR",
        permissions=frozenset({Permission.READ_TRANSACTION, Permission.READ_EVIDENCE}),
        issued_by="test-suite",
    )


def _setup(tmp_path: Path):
    db_file = tmp_path / "registry_exec.db"
    engine = create_db_engine(f"sqlite:///{db_file}")
    init_db(engine)
    sf = create_session_factory(engine)
    handlers = CapabilityHandlerRegistry()
    return (
        sf,
        AgentRegistryService(sf),
        CapabilityRegistryService(sf),
        CapabilityExecutionService(sf, handlers),
        handlers,
    )


def test_execution_lifecycle_correlation_and_version_resolution(tmp_path: Path) -> None:
    _, agent_svc, cap_svc, exec_svc, handlers = _setup(tmp_path)
    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="exec-agent",
            name="Execution Agent",
            description="Tests lifecycle",
            agent_type="INVESTIGATOR",
            version="2.1.0",
        )
    )
    for ver in ("1.0.0", "1.2.0", "2.0.0"):
        cap_svc.register_capability(
            RegisterCapabilityRequest(
                capability_id="tx_pattern",
                name="Tx Pattern",
                description=f"v{ver}",
                version=ver,
                input_schema=ANY_IN,
                output_schema=ECHO_OUT,
                is_enabled=(ver != "2.0.0"),  # v2.0.0 disabled -> 1.2.0 should resolve
            )
        )
        cap_svc.associate_agent_capability(
            AssociateAgentCapabilityRequest(
                agent_id="exec-agent", capability_id="tx_pattern", capability_version=ver
            )
        )
        handlers.register("tx_pattern", ver, EchoAnalysisHandler(handler_version="1.0.1"))

    # Omitted version resolves highest enabled + associated + handler-registered version (1.2.0)
    res = exec_svc.execute(
        CapabilityExecutionRequest(
            agent_id="exec-agent",
            capability_id="tx_pattern",
            input_payload={"value": "sample"},
            correlation_id="corr-xyz-99",
        ),
        principal=_principal(),
    )
    assert res.status == ExecutionStatus.SUCCEEDED
    assert res.agent_version == "2.1.0"
    assert res.capability_version == "1.2.0"
    assert res.handler_version == "1.0.1"
    assert res.correlation_id == "corr-xyz-99"
    assert res.started_at is not None and res.completed_at is not None
    assert res.duration_ms is not None and res.duration_ms >= 0

    history = exec_svc.list_executions(correlation_id="corr-xyz-99")
    assert len(history) == 1
    assert history[0].execution_id == res.execution_id


def test_handler_exception_sanitized_and_cooperative_timeout(tmp_path: Path) -> None:
    _, agent_svc, cap_svc, exec_svc, handlers = _setup(tmp_path)
    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="fail-agent",
            name="Fail Agent",
            description="Tests failures & timeouts",
            agent_type="INVESTIGATOR",
            version="1.0.0",
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="will_fail",
            name="Will Fail",
            description="Throws exception",
            version="1.0.0",
            input_schema=ANY_IN,
            output_schema=DONE_OUT,
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="will_timeout",
            name="Will Timeout",
            description="Sleeps cooperatively beyond 1s",
            version="1.0.0",
            input_schema=ANY_IN,
            output_schema=DONE_OUT,
            timeout_seconds=1,
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="fail-agent", capability_id="will_fail", capability_version="1.0.0"
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="fail-agent", capability_id="will_timeout", capability_version="1.0.0"
        )
    )
    handlers.register("will_fail", "1.0.0", _FailingHandler())
    handlers.register("will_timeout", "1.0.0", CooperativeSleepHandler(sleep_seconds=3.0))

    with pytest.raises(CapabilityExecutionFailedError) as fail_exc:
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="fail-agent",
                capability_id="will_fail",
                capability_version="1.0.0",
                input_payload={"value": "boom"},
            ),
            principal=_principal(),
        )
    failed_row = exec_svc.get_execution(fail_exc.value.execution_id or "")
    assert failed_row.status == ExecutionStatus.FAILED
    assert failed_row.error_code == "HANDLER_EXCEPTION"
    assert "C:\\Users" not in (failed_row.error_message or "")
    assert "<path>" in (failed_row.error_message or "")

    start = time.monotonic()
    with pytest.raises(CapabilityTimeoutError) as to_exc:
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="fail-agent",
                capability_id="will_timeout",
                capability_version="1.0.0",
                input_payload={"value": "slow"},
            ),
            principal=_principal(),
        )
    elapsed = time.monotonic() - start
    assert elapsed < 2.5  # shutdown(wait=False) returns promptly without waiting 3s
    timed_out_row = exec_svc.get_execution(to_exc.value.execution_id or "")
    assert timed_out_row.status == ExecutionStatus.TIMED_OUT
    assert timed_out_row.error_code == "EXECUTION_TIMEOUT"
    assert timed_out_row.output_payload is None


def test_scoped_idempotency_replay_conflict_terminal_and_concurrent(tmp_path: Path) -> None:
    _, agent_svc, cap_svc, exec_svc, handlers = _setup(tmp_path)
    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="idem-agent",
            name="Idem Agent",
            description="Tests scoped idempotency",
            agent_type="INVESTIGATOR",
            version="1.0.0",
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="idem_cap",
            name="Idem Cap",
            description="Echo",
            version="1.0.0",
            input_schema=ANY_IN,
            output_schema=DONE_OUT,
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="idem_cap",
            name="Idem Cap",
            description="v2",
            version="2.0.0",
            input_schema=ANY_IN,
            output_schema=DONE_OUT,
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="idem_fail",
            name="Idem Fail",
            description="Fails",
            version="1.0.0",
            input_schema=ANY_IN,
            output_schema=DONE_OUT,
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="idem-agent", capability_id="idem_cap", capability_version="1.0.0"
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="idem-agent", capability_id="idem_cap", capability_version="2.0.0"
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="idem-agent", capability_id="idem_fail", capability_version="1.0.0"
        )
    )

    barrier = _BarrierHandler()
    handlers.register("idem_cap", "1.0.0", barrier)
    handlers.register(
        "idem_cap", "2.0.0", CooperativeSleepHandler(sleep_seconds=0.01)
    )
    handlers.register("idem_fail", "1.0.0", _FailingHandler())

    results: list[Any] = []
    errors: list[Exception] = []

    def _run_first() -> None:
        try:
            results.append(
                exec_svc.execute(
                    CapabilityExecutionRequest(
                        agent_id="idem-agent",
                        capability_id="idem_cap",
                        capability_version="1.0.0",
                        input_payload={"value": "same"},
                        idempotency_key="shared-key-1",
                    ),
                    principal=_principal("p1"),
                )
            )
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_run_first)
    t1.start()
    assert barrier.entered.wait(timeout=3.0)

    # Concurrent duplicate while RUNNING must be blocked with ExecutionInProgressError
    with pytest.raises(ExecutionInProgressError):
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="idem-agent",
                capability_id="idem_cap",
                capability_version="1.0.0",
                input_payload={"value": "same"},
                idempotency_key="shared-key-1",
            ),
            principal=_principal("p1"),
        )

    barrier.release.set()
    t1.join(timeout=5.0)
    assert not errors
    assert len(results) == 1
    assert barrier.calls == 1

    # Replay after SUCCEEDED returns exact persisted record without invoking handler
    replayed = exec_svc.execute(
        CapabilityExecutionRequest(
            agent_id="idem-agent",
            capability_id="idem_cap",
            capability_version="1.0.0",
            input_payload={"value": "same"},
            idempotency_key="shared-key-1",
        ),
        principal=_principal("p1"),
    )
    assert replayed.execution_id == results[0].execution_id
    assert barrier.calls == 1

    # Different input under same scope raises conflict
    with pytest.raises(ExecutionIdempotencyConflictError):
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="idem-agent",
                capability_id="idem_cap",
                capability_version="1.0.0",
                input_payload={"value": "different"},
                idempotency_key="shared-key-1",
            ),
            principal=_principal("p1"),
        )

    # Same key under different principal or different version does NOT collide
    diff_principal = exec_svc.execute(
        CapabilityExecutionRequest(
            agent_id="idem-agent",
            capability_id="idem_cap",
            capability_version="1.0.0",
            input_payload={"value": "same"},
            idempotency_key="shared-key-1",
        ),
        principal=_principal("p2"),
    )
    assert diff_principal.execution_id != results[0].execution_id

    diff_version = exec_svc.execute(
        CapabilityExecutionRequest(
            agent_id="idem-agent",
            capability_id="idem_cap",
            capability_version="2.0.0",
            input_payload={"value": "same"},
            idempotency_key="shared-key-1",
        ),
        principal=_principal("p1"),
    )
    assert diff_version.capability_version == "2.0.0"

    # Retrying failed execution with same scoped key raises ExecutionIdempotencyTerminalError
    with pytest.raises(CapabilityExecutionFailedError):
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="idem-agent",
                capability_id="idem_fail",
                capability_version="1.0.0",
                input_payload={"value": "x"},
                idempotency_key="fail-key",
            ),
            principal=_principal("p1"),
        )
    with pytest.raises(ExecutionIdempotencyTerminalError):
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="idem-agent",
                capability_id="idem_fail",
                capability_version="1.0.0",
                input_payload={"value": "x"},
                idempotency_key="fail-key",
            ),
            principal=_principal("p1"),
        )


def test_concurrent_cancellation_wins_race_and_blocks_succeeded(tmp_path: Path) -> None:
    _, agent_svc, cap_svc, exec_svc, handlers = _setup(tmp_path)
    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="race-agent",
            name="Race Agent",
            description="Cancel vs complete race",
            agent_type="INVESTIGATOR",
            version="1.0.0",
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="race_cap",
            name="Race Cap",
            description="Barrier",
            version="1.0.0",
            input_schema=ANY_IN,
            output_schema=DONE_OUT,
            timeout_seconds=10,
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="race-agent", capability_id="race_cap", capability_version="1.0.0"
        )
    )
    barrier = _BarrierHandler()
    handlers.register("race_cap", "1.0.0", barrier)

    errors: list[Exception] = []

    def _run_exec() -> None:
        try:
            exec_svc.execute(
                CapabilityExecutionRequest(
                    agent_id="race-agent",
                    capability_id="race_cap",
                    capability_version="1.0.0",
                    input_payload={"value": "race"},
                    correlation_id="corr-race-1",
                ),
                principal=_principal(),
            )
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=_run_exec)
    thread.start()
    assert barrier.entered.wait(timeout=3.0)

    running_rows = exec_svc.list_executions(correlation_id="corr-race-1")
    assert len(running_rows) == 1
    exec_id = running_rows[0].execution_id
    assert running_rows[0].status == ExecutionStatus.RUNNING

    cancelled = exec_svc.cancel_execution(
        exec_id, principal=_principal(), reason="Operator cancelled"
    )
    assert cancelled.status == ExecutionStatus.CANCELLED

    barrier.release.set()
    thread.join(timeout=5.0)
    assert len(errors) == 1
    assert isinstance(errors[0], ExecutionAlreadyTerminalError)

    final_row = exec_svc.get_execution(exec_id)
    assert final_row.status == ExecutionStatus.CANCELLED
    assert final_row.output_payload is None

    # Attempting to cancel again fails
    with pytest.raises(ExecutionAlreadyTerminalError):
        exec_svc.cancel_execution(exec_id, principal=_principal())


def test_handler_completion_wins_against_late_cancellation(tmp_path: Path) -> None:
    _, agent_svc, cap_svc, exec_svc, handlers = _setup(tmp_path)
    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="win-agent",
            name="Win Agent",
            description="Completion wins race",
            agent_type="INVESTIGATOR",
            version="1.0.0",
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="win_cap",
            name="Win Cap",
            description="Barrier",
            version="1.0.0",
            input_schema=ANY_IN,
            output_schema=DONE_OUT,
            timeout_seconds=10,
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="win-agent", capability_id="win_cap", capability_version="1.0.0"
        )
    )
    barrier = _BarrierHandler()
    handlers.register("win_cap", "1.0.0", barrier)

    results: list[Any] = []
    errors: list[Exception] = []

    def _run_exec() -> None:
        try:
            results.append(
                exec_svc.execute(
                    CapabilityExecutionRequest(
                        agent_id="win-agent",
                        capability_id="win_cap",
                        capability_version="1.0.0",
                        input_payload={"value": "win"},
                        correlation_id="corr-win-1",
                    ),
                    principal=_principal(),
                )
            )
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=_run_exec)
    thread.start()
    assert barrier.entered.wait(timeout=3.0)
    exec_id = exec_svc.list_executions(correlation_id="corr-win-1")[0].execution_id

    # Handler completes first
    barrier.release.set()
    thread.join(timeout=5.0)
    assert not errors
    assert len(results) == 1
    assert results[0].status == ExecutionStatus.SUCCEEDED

    # Late cancellation must be rejected and leave SUCCEEDED + output intact
    with pytest.raises(ExecutionAlreadyTerminalError):
        exec_svc.cancel_execution(exec_id, principal=_principal())
    final_row = exec_svc.get_execution(exec_id)
    assert final_row.status == ExecutionStatus.SUCCEEDED
    assert final_row.output_payload == {"completed": True}


def test_unauthorized_cancellation_does_not_signal_or_stop_running_execution(
    tmp_path: Path,
) -> None:
    _, agent_svc, cap_svc, exec_svc, handlers = _setup(tmp_path)
    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="unauth-cancel-agent",
            name="Unauth Cancel Agent",
            description="Tests unauthorized cancellation during RUNNING",
            agent_type="INVESTIGATOR",
            version="1.0.0",
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="unauth_cancel_cap",
            name="Unauth Cancel Cap",
            description="Barrier",
            version="1.0.0",
            input_schema=ANY_IN,
            output_schema=DONE_OUT,
            timeout_seconds=10,
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="unauth-cancel-agent",
            capability_id="unauth_cancel_cap",
            capability_version="1.0.0",
        )
    )
    barrier = _BarrierHandler()
    handlers.register("unauth_cancel_cap", "1.0.0", barrier)

    results: list[Any] = []
    errors: list[Exception] = []

    def _run_exec() -> None:
        try:
            results.append(
                exec_svc.execute(
                    CapabilityExecutionRequest(
                        agent_id="unauth-cancel-agent",
                        capability_id="unauth_cancel_cap",
                        capability_version="1.0.0",
                        input_payload={"value": "running"},
                        correlation_id="corr-unauth-cancel",
                    ),
                    principal=_principal("owner-principal"),
                )
            )
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=_run_exec)
    thread.start()
    assert barrier.entered.wait(timeout=3.0)
    exec_id = exec_svc.list_executions(correlation_id="corr-unauth-cancel")[0].execution_id

    # Unrelated principal attempts cancel while RUNNING
    with pytest.raises(PermissionDeniedError):
        exec_svc.cancel_execution(exec_id, principal=_principal("attacker-principal"))

    # Execution remains RUNNING and its active cancel_event was NOT signaled
    assert exec_svc.get_execution(exec_id).status == ExecutionStatus.RUNNING
    assert not exec_svc._active_cancel_events[exec_id].is_set()

    barrier.release.set()
    thread.join(timeout=5.0)
    assert not errors
    assert len(results) == 1
    assert results[0].status == ExecutionStatus.SUCCEEDED


def test_failure_persistence_error_is_observable_and_preserves_original_cause(
    tmp_path: Path,
) -> None:
    sf, agent_svc, cap_svc, _, handlers = _setup(tmp_path)
    from app.registry.repository import RegistryRepository

    class _FailingPersistenceRepo(RegistryRepository):
        def transition_running_to_terminal_failure(self, *args: Any, **kwargs: Any) -> bool:
            raise RuntimeError("Simulated DB failure on terminal update")

    broken_exec_svc = CapabilityExecutionService(
        sf, handlers, repository=_FailingPersistenceRepo()
    )
    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="persist-fail-agent",
            name="Persist Fail Agent",
            description="Tests failure persistence error",
            agent_type="INVESTIGATOR",
            version="1.0.0",
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="pf_exception",
            name="PF Exception",
            description="Fails",
            version="1.0.0",
            input_schema=ANY_IN,
            output_schema=DONE_OUT,
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="pf_timeout",
            name="PF Timeout",
            description="Times out",
            version="1.0.0",
            input_schema=ANY_IN,
            output_schema=DONE_OUT,
            timeout_seconds=1,
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="persist-fail-agent",
            capability_id="pf_exception",
            capability_version="1.0.0",
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="persist-fail-agent",
            capability_id="pf_timeout",
            capability_version="1.0.0",
        )
    )
    handlers.register("pf_exception", "1.0.0", _FailingHandler())
    handlers.register("pf_timeout", "1.0.0", CooperativeSleepHandler(sleep_seconds=2.5))

    # 1. Persistence failure during handler exception recording
    with pytest.raises(ExecutionPersistenceError) as exc1:
        broken_exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="persist-fail-agent",
                capability_id="pf_exception",
                capability_version="1.0.0",
                input_payload={"value": "boom"},
            ),
            principal=_principal(),
        )
    assert exc1.value.execution_id is not None
    assert isinstance(exc1.value.original_error, RuntimeError)
    assert "Simulated DB failure" in (exc1.value.persistence_error or "")
    # DB row remains RUNNING (never falsely marked FAILED)
    assert (
        broken_exec_svc.get_execution(exc1.value.execution_id).status
        == ExecutionStatus.RUNNING
    )

    # 2. Persistence failure during timeout recording
    with pytest.raises(ExecutionPersistenceError) as exc2:
        broken_exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id="persist-fail-agent",
                capability_id="pf_timeout",
                capability_version="1.0.0",
                input_payload={"value": "slow"},
            ),
            principal=_principal(),
        )
    assert exc2.value.execution_id is not None
    assert exc2.value.original_error is not None
    assert (
        broken_exec_svc.get_execution(exc2.value.execution_id).status
        == ExecutionStatus.RUNNING
    )


def test_m3_reference_handler_reads_without_modifying_m3_or_m2(tmp_path: Path) -> None:
    sf, agent_svc, cap_svc, exec_svc, handlers = _setup(tmp_path)
    ledger_svc = LedgerService(sf, high_value_threshold_minor_units=200_000)
    sim_svc = SimulatorService(sf, ledger_svc)
    start = datetime(2026, 7, 1, 0, 0, 0, tzinfo=timezone.utc)
    sim_svc.generate_normal_transactions(
        seed=7,
        num_transactions=1,
        start_date=start,
        end_date=start + timedelta(days=3),
        run_id="m4-m3-ref",
    )
    txn = sim_svc.list_transactions_for_run("m4-m3-ref")[0]
    ev_ids = [ev.evidence_id for ev in sim_svc.list_generated_evidence(txn.transaction_id)]

    agent_svc.register_agent(
        RegisterAgentRequest(
            agent_id="m3-reader",
            name="M3 Reference Reader",
            description="Reads M3 synthetic transaction safely",
            agent_type="INSPECTOR",
            version="1.0.0",
        )
    )
    cap_svc.register_capability(
        RegisterCapabilityRequest(
            capability_id="transaction_pattern_analysis",
            name="Transaction Pattern Reference",
            description="M4 read-only M3 reference capability",
            version="1.0.0",
            input_schema=M3TransactionReferenceInput.model_json_schema(),
            output_schema=M3TransactionReferenceOutput.model_json_schema(),
            required_permissions=[Permission.READ_TRANSACTION, Permission.READ_EVIDENCE],
        )
    )
    cap_svc.associate_agent_capability(
        AssociateAgentCapabilityRequest(
            agent_id="m3-reader",
            capability_id="transaction_pattern_analysis",
            capability_version="1.0.0",
        )
    )
    handlers.register(
        "transaction_pattern_analysis", "1.0.0", M3ReferenceInspectorHandler(sf)
    )

    out = exec_svc.execute(
        CapabilityExecutionRequest(
            agent_id="m3-reader",
            capability_id="transaction_pattern_analysis",
            capability_version="1.0.0",
            input_payload={
                "run_id": "m4-m3-ref",
                "transaction_id": txn.transaction_id,
                "evidence_ids": ev_ids,
            },
        ),
        principal=_principal(),
    )
    assert out.status == ExecutionStatus.SUCCEEDED
    assert out.output_payload is not None
    assert out.output_payload["transaction_id"] == txn.transaction_id
    assert out.output_payload["gross_amount_minor_units"] == txn.gross_amount
    assert out.output_payload["is_synthetic"] is True
    assert ledger_svc.get_sale_summary(txn.transaction_id).held_balance == txn.gross_amount
