"""Tests for deterministic finding fingerprint deduplication and provenance links."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database.session import (  # noqa: E402
    create_db_engine,
    create_session_factory,
    init_db,
)
from app.investigation.models import InvestigationStepAttempt  # noqa: E402
from app.investigation.provenance import compute_finding_fingerprint  # noqa: E402
from app.investigation.service import (  # noqa: E402
    InvestigationService,
    register_investigation_capabilities,
)
from app.ledger.service import LedgerService  # noqa: E402
from app.registry.handlers import CapabilityHandlerRegistry  # noqa: E402
from app.registry.permissions import ExecutionPrincipal  # noqa: E402
from app.registry.service import CapabilityExecutionService  # noqa: E402
from app.schemas.investigation import AttemptStatus, StartInvestigationRequest  # noqa: E402
from app.schemas.registry import Permission  # noqa: E402
from app.schemas.simulator import ScenarioType, SimulationConfig  # noqa: E402
from app.simulator.service import SimulatorService  # noqa: E402


def _principal() -> ExecutionPrincipal:
    return ExecutionPrincipal(
        principal_id="inv-orch-dedup",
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


def test_distinct_findings_with_same_code_persist_while_equivalent_findings_deduplicate(
    tmp_path: Path,
) -> None:
    db_url = f"sqlite:///{tmp_path / 'm5_dedup.db'}"
    engine = create_db_engine(db_url)
    init_db(engine)
    sf = create_session_factory(engine)
    handlers = CapabilityHandlerRegistry()
    register_investigation_capabilities(sf, handlers)
    exec_svc = CapabilityExecutionService(sf, handlers)
    inv_svc = InvestigationService(sf, exec_svc)
    ledger_svc = LedgerService(sf, high_value_threshold_minor_units=100_000)
    sim_svc = SimulatorService(sf, ledger_service=ledger_svc)

    sim_run = sim_svc.run_simulation(
        SimulationConfig(
            seed=404,
            num_creators=2,
            num_buyers=4,
            products_per_creator=2,
            num_transactions=8,
            scenario_distribution={ScenarioType.SUSPICIOUS_DELIVERY_ANOMALY: 4, ScenarioType.NORMAL_SINGLE_PURCHASE: 4},
            start_date=datetime(2026, 8, 1, tzinfo=timezone.utc),
            end_date=datetime(2026, 8, 15, tzinfo=timezone.utc),
        )
    )
    txns = sim_svc.list_transactions_for_run(sim_run.run_id)
    detail = inv_svc.start_investigation(
        StartInvestigationRequest(
            run_id=sim_run.run_id,
            transaction_id=txns[0].transaction_id,
            idempotency_key="dedup-test-1",
        ),
        principal=_principal(),
        execute_immediately=False,
    )
    inv_id = detail.investigation.investigation_id
    step = detail.steps[1]

    # Verify two distinct observations sharing the exact same (investigation_id, capability_id, finding_code)
    # compute distinct fingerprints and remain independently traceable.
    fp_a = compute_finding_fingerprint(
        investigation_id=inv_id,
        capability_id="entity_relationship_analysis",
        finding_code="SHARED_DEVICE_ACROSS_BUYERS",
        category="entity_link",
        subject_identifiers={"device_id": "sim-dev-aaa", "buyer_id": txns[0].buyer_id},
        evidence_identifiers=[f"sim_delivery_events:{sim_run.run_id}:deliv-00001"],
    )
    fp_b = compute_finding_fingerprint(
        investigation_id=inv_id,
        capability_id="entity_relationship_analysis",
        finding_code="SHARED_DEVICE_ACROSS_BUYERS",
        category="entity_link",
        subject_identifiers={"device_id": "sim-dev-bbb", "buyer_id": txns[0].buyer_id},
        evidence_identifiers=[f"sim_delivery_events:{sim_run.run_id}:deliv-00002"],
    )
    assert fp_a != fp_b

    # Equivalent observation with reordered evidence identifiers produces identical fingerprint
    fp_a_reordered = compute_finding_fingerprint(
        investigation_id=inv_id,
        capability_id="entity_relationship_analysis",
        finding_code="SHARED_DEVICE_ACROSS_BUYERS",
        category="entity_link",
        subject_identifiers={"buyer_id": txns[0].buyer_id, "device_id": "sim-dev-aaa"},
        evidence_identifiers=[
            f"sim_delivery_events:{sim_run.run_id}:deliv-00001",
            f"sim_delivery_events:{sim_run.run_id}:deliv-00001",
        ],
    )
    assert fp_a == fp_a_reordered

    # Simulate at-least-once re-ingestion across two different M4 executions on the same investigation
    now = datetime.now(timezone.utc)
    payload_two_clusters = {
        "evidence_items": [
            {
                "source_table": "sim_transactions",
                "source_record_id": txns[0].transaction_id,
                "summary": "Txn 0",
                "attributes": {},
            },
            {
                "source_table": "sim_transactions",
                "source_record_id": txns[1].transaction_id,
                "summary": "Txn 1",
                "attributes": {},
            },
        ],
        "findings": [
            {
                "finding_code": "MISSING_DELIVERY_EVIDENCE",
                "category": "delivery",
                "severity": "HIGH",
                "is_benign_signal": False,
                "score_contribution": 25,
                "confidence_score": 90,
                "subject_identifiers": {"transaction_id": txns[0].transaction_id},
                "evidence_refs": [
                    {"source_table": "sim_transactions", "source_record_id": txns[0].transaction_id}
                ],
                "metrics": {},
                "summary": "Missing delivery on txn 0",
            },
            {
                "finding_code": "MISSING_DELIVERY_EVIDENCE",
                "category": "delivery",
                "severity": "HIGH",
                "is_benign_signal": False,
                "score_contribution": 25,
                "confidence_score": 90,
                "subject_identifiers": {"transaction_id": txns[1].transaction_id},
                "evidence_refs": [
                    {"source_table": "sim_transactions", "source_record_id": txns[1].transaction_id}
                ],
                "metrics": {},
                "summary": "Missing delivery on txn 1",
            },
        ],
    }

    session = sf()
    try:
        for att_num, exec_id in ((1, "exec-at-least-once-1"), (2, "exec-at-least-once-2")):
            att = InvestigationStepAttempt(
                attempt_id=f"att-dedup-{att_num}",
                investigation_id=inv_id,
                step_id=step.step_id,
                attempt_number=att_num,
                idempotency_key=f"m5:{inv_id}:{step.step_id}:att:{att_num}",
                input_fingerprint="a" * 64,
                normalized_input_json={"run_id": sim_run.run_id, "transaction_id": txns[0].transaction_id},
                resolved_agent_id=step.agent_id,
                resolved_capability_id=step.capability_id,
                resolved_capability_version="1.0.0",
                caller_principal_id="inv-orch-dedup",
                fencing_token=att_num,
                created_by_runtime_instance_id="rt-dedup",
                status=AttemptStatus.PLANNED.value,
                created_at=now,
            )
            session.add(att)
            session.flush()
            inv_svc._ingest_step_outputs(
                session,
                inv=detail.investigation,
                step=step,  # type: ignore[arg-type]
                attempt_id=att.attempt_id,
                m4_execution_id=exec_id,
                output_payload=payload_two_clusters,
            )
        session.commit()
    finally:
        session.close()

    after = inv_svc.get_investigation(inv_id)
    # Two distinct findings with the same finding_code both survived (no over-broad collision)
    # AND were NOT duplicated across the two at-least-once executions!
    assert len(after.findings) == 2
    assert {f.finding_code for f in after.findings} == {"MISSING_DELIVERY_EVIDENCE"}
    # Evidence items deduplicated to 2 rows
    assert len(after.evidence) == 2
    # Provenance preserved for both executions (2 findings x 2 executions = 4 links)
    assert len(after.finding_links) == 4
    assert {lnk.m4_execution_id for lnk in after.finding_links} == {
        "exec-at-least-once-1",
        "exec-at-least-once-2",
    }
