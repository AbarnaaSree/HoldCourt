"""Tests for full M5 investigation orchestration, integer risk scoring, INDETERMINATE states, and M2/M3 read-only guarantees."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database.session import (  # noqa: E402
    create_db_engine,
    create_session_factory,
    init_db,
)
from app.investigation.analyzers import score_investigation_risk  # noqa: E402
from app.investigation.contracts import RiskAssessmentInput  # noqa: E402
from app.investigation.exceptions import (  # noqa: E402
    InvestigationIdempotencyConflictError,
    InvestigationNotFoundError,
)
from app.investigation.service import (  # noqa: E402
    InvestigationService,
    register_investigation_capabilities,
)
from app.ledger.models import LedgerEvent, LedgerSale  # noqa: E402
from app.ledger.service import LedgerService  # noqa: E402
from app.registry.handlers import CapabilityHandlerRegistry  # noqa: E402
from app.registry.permissions import ExecutionPrincipal  # noqa: E402
from app.registry.service import CapabilityExecutionService  # noqa: E402
from app.schemas.investigation import (  # noqa: E402
    BaselineCoverage,
    BaselineSamplingMetadata,
    EvidenceRefSchema,
    FindingCandidateSchema,
    FindingSeverity,
    InvestigationStatus,
    RecommendedAction,
    RiskBand,
    StartInvestigationRequest,
    StepStatus,
)
from app.schemas.registry import Permission  # noqa: E402
from app.schemas.simulator import ScenarioType, SimulationConfig  # noqa: E402
from app.simulator.service import SimulatorService  # noqa: E402


def _principal() -> ExecutionPrincipal:
    return ExecutionPrincipal(
        principal_id="inv-orch-engine",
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
    db_url = f"sqlite:///{tmp_path / 'm5_engine.db'}"
    engine = create_db_engine(db_url)
    init_db(engine)
    sf = create_session_factory(engine)
    handlers = CapabilityHandlerRegistry()
    register_investigation_capabilities(sf, handlers)
    exec_svc = CapabilityExecutionService(sf, handlers)
    inv_svc = InvestigationService(sf, exec_svc)
    ledger_svc = LedgerService(sf, high_value_threshold_minor_units=100_000)
    sim_svc = SimulatorService(sf, ledger_service=ledger_svc)
    return sf, sim_svc, inv_svc


def test_full_investigation_workflow_persists_report_and_leaves_m2_m3_untouched(
    tmp_path: Path,
) -> None:
    sf, sim_svc, inv_svc = _setup(tmp_path)
    sim_run = sim_svc.run_simulation(
        SimulationConfig(
            seed=101,
            num_creators=2,
            num_buyers=4,
            products_per_creator=2,
            num_transactions=8,
            start_date=datetime(2026, 5, 1, tzinfo=timezone.utc),
            end_date=datetime(2026, 5, 20, tzinfo=timezone.utc),
        )
    )
    txns = sim_svc.list_transactions_for_run(sim_run.run_id)
    target = next(t for t in txns if t.ledger_sale_id is not None)

    session = sf()
    try:
        before_sales = session.query(LedgerSale).count()
        before_events = session.query(LedgerEvent).count()
    finally:
        session.close()

    detail = inv_svc.start_investigation(
        StartInvestigationRequest(
            run_id=sim_run.run_id,
            transaction_id=target.transaction_id,
            idempotency_key="eng-inv-1",
        ),
        principal=_principal(),
    )

    assert detail.investigation.status == InvestigationStatus.COMPLETED
    assert len(detail.steps) == 7
    assert all(s.status == StepStatus.SUCCEEDED for s in detail.steps)
    assert detail.report is not None
    assert isinstance(detail.report.risk_score, int)
    assert isinstance(detail.report.confidence_score, int)
    assert detail.report.verified_evidence_count >= 1
    assert "not fraud probability" in detail.report.score_breakdown.interpretation_notice

    # M2 ledger must remain untouched
    session = sf()
    try:
        assert session.query(LedgerSale).count() == before_sales
        assert session.query(LedgerEvent).count() == before_events
    finally:
        session.close()

    # Idempotent replay returns same investigation without re-running
    replay = inv_svc.start_investigation(
        StartInvestigationRequest(
            run_id=sim_run.run_id,
            transaction_id=target.transaction_id,
            idempotency_key="eng-inv-1",
        ),
        principal=_principal(),
    )
    assert replay.investigation.investigation_id == detail.investigation.investigation_id
    assert len(replay.attempts) == len(detail.attempts)

    # Reusing idempotency key with different transaction raises conflict
    other = next(t for t in txns if t.transaction_id != target.transaction_id)
    with pytest.raises(InvestigationIdempotencyConflictError):
        inv_svc.start_investigation(
            StartInvestigationRequest(
                run_id=sim_run.run_id,
                transaction_id=other.transaction_id,
                idempotency_key="eng-inv-1",
            ),
            principal=_principal(),
        )


def test_integer_risk_scoring_caps_duplicate_suppression_benign_and_indeterminate() -> None:
    refs = [EvidenceRefSchema(source_table="sim_transactions", source_record_id="run-1:txn-001")]
    findings = [
        FindingCandidateSchema(
            finding_code="CARD_TESTING_BURST",
            category="velocity",
            severity=FindingSeverity.HIGH,
            is_benign_signal=False,
            score_contribution=30,
            confidence_score=90,
            subject_identifiers={"buyer_id": "b1"},
            evidence_refs=refs,
            summary="First burst",
        ),
        FindingCandidateSchema(
            finding_code="CARD_TESTING_BURST",
            category="velocity",
            severity=FindingSeverity.HIGH,
            is_benign_signal=False,
            score_contribution=30,
            confidence_score=90,
            subject_identifiers={"buyer_id": "b2"},
            evidence_refs=refs,
            summary="Second burst",
        ),
        FindingCandidateSchema(
            finding_code="CARD_TESTING_BURST",
            category="velocity",
            severity=FindingSeverity.HIGH,
            is_benign_signal=False,
            score_contribution=30,
            confidence_score=90,
            subject_identifiers={"buyer_id": "b3"},
            evidence_refs=refs,
            summary="Third burst",
        ),
        FindingCandidateSchema(
            finding_code="ESTABLISHED_BUYER_CADENCE",
            category="velocity",
            severity=FindingSeverity.INFO,
            is_benign_signal=True,
            score_contribution=-5,
            confidence_score=90,
            subject_identifiers={"buyer_id": "b1"},
            evidence_refs=refs,
            summary="Established account",
        ),
    ]
    out = score_investigation_risk(
        RiskAssessmentInput(
            run_id="run-1",
            transaction_id="run-1:txn-001",
            findings=findings,
            verified_evidence_count=3,
            missing_evidence_count=0,
            baseline_sampling=BaselineSamplingMetadata(
                baseline_sample_size=5,
                baseline_query_limit=5,
                baseline_total_comparable_count=20,
                baseline_truncated=True,
                baseline_coverage=BaselineCoverage.INCOMPLETE,
                baseline_ordering="created_at ASC, product_id ASC",
                baseline_scope="run_currency_same_category",
                confidence_penalty_applied=30,
                confidence_adjustment_reason="INCOMPLETE_BASELINE_COVERAGE",
            ),
            any_query_truncated=True,
            upstream_failed_steps=0,
        )
    )
    # Raw points = 90; duplicate suppression reduces 2nd to 15 and 3rd to 0 (suppressed=45);
    # category cap on velocity is 35; benign deduction subtracts 5 -> 30.
    assert out.raw_risk_points == 90
    assert out.duplicate_suppressed_points == 45
    assert out.capped_category_points["velocity"] == 35
    assert out.benign_deduction_points == 5
    assert out.risk_score == 30
    assert out.risk_band == RiskBand.LOW.value
    # Incomplete baseline + truncated query + conflicting signals strictly reduces confidence
    assert out.confidence_score <= 70
    assert "incomplete_baseline_coverage" in out.confidence_penalties

    # Missing evidence / upstream failure forces INDETERMINATE
    indet = score_investigation_risk(
        RiskAssessmentInput(
            run_id="run-1",
            transaction_id="run-1:txn-001",
            findings=findings,
            verified_evidence_count=1,
            missing_evidence_count=1,
            upstream_failed_steps=1,
        )
    )
    assert indet.is_indeterminate is True
    assert indet.risk_band == RiskBand.INDETERMINATE.value
    assert indet.recommended_action == RecommendedAction.MANUAL_REVIEW_INDETERMINATE.value


def test_cross_run_transaction_lookup_rejected(tmp_path: Path) -> None:
    _, sim_svc, inv_svc = _setup(tmp_path)
    run_a = sim_svc.run_simulation(
        SimulationConfig(
            seed=1,
            num_creators=1,
            num_buyers=1,
            products_per_creator=1,
            num_transactions=2,
            start_date=datetime(2026, 5, 1, tzinfo=timezone.utc),
            end_date=datetime(2026, 5, 5, tzinfo=timezone.utc),
        )
    )
    run_b = sim_svc.run_simulation(
        SimulationConfig(
            seed=2,
            num_creators=1,
            num_buyers=1,
            products_per_creator=1,
            num_transactions=2,
            start_date=datetime(2026, 5, 1, tzinfo=timezone.utc),
            end_date=datetime(2026, 5, 5, tzinfo=timezone.utc),
        )
    )
    txn_b = sim_svc.list_transactions_for_run(run_b.run_id)[0]
    with pytest.raises(InvestigationNotFoundError):
        inv_svc.start_investigation(
            StartInvestigationRequest(
                run_id=run_a.run_id,
                transaction_id=txn_b.transaction_id,
            ),
            principal=_principal(),
        )
