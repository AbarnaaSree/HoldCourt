"""Tests for M5 capability registration, contracts, bounded queries, and deterministic baseline sampling."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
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
from app.investigation.analyzers import analyze_transaction_pattern  # noqa: E402
from app.investigation.contracts import (  # noqa: E402
    INVESTIGATION_AGENT_ID,
    INVESTIGATION_CAPABILITY_SPECS,
    INVESTIGATION_CAPABILITY_VERSION,
)
from app.investigation.service import register_investigation_capabilities  # noqa: E402
from app.ledger.service import LedgerService  # noqa: E402
from app.registry.exceptions import PermissionDeniedError  # noqa: E402
from app.registry.handlers import CapabilityHandlerRegistry  # noqa: E402
from app.registry.permissions import ExecutionPrincipal  # noqa: E402
from app.registry.service import (  # noqa: E402
    AgentRegistryService,
    CapabilityExecutionService,
    CapabilityRegistryService,
)
from app.schemas.investigation import BaselineCoverage  # noqa: E402
from app.schemas.registry import CapabilityExecutionRequest, Permission  # noqa: E402
from app.schemas.simulator import ScenarioType, SimulationConfig  # noqa: E402
from app.simulator.models import SimProduct  # noqa: E402
from app.simulator.service import SimulatorService  # noqa: E402


def _full_investigation_principal(pid: str = "inv-orch-1") -> ExecutionPrincipal:
    return ExecutionPrincipal(
        principal_id=pid,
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
    db_url = f"sqlite:///{tmp_path / 'm5_caps.db'}"
    engine = create_db_engine(db_url)
    init_db(engine)
    sf = create_session_factory(engine)
    handlers = CapabilityHandlerRegistry()
    register_investigation_capabilities(sf, handlers)
    agent_svc = AgentRegistryService(sf)
    cap_svc = CapabilityRegistryService(sf)
    exec_svc = CapabilityExecutionService(sf, handlers)
    ledger_svc = LedgerService(sf, high_value_threshold_minor_units=100_000)
    sim_svc = SimulatorService(sf, ledger_service=ledger_svc)
    return sf, agent_svc, cap_svc, exec_svc, sim_svc


def test_register_all_seven_investigation_capabilities_idempotently(tmp_path: Path) -> None:
    sf, agent_svc, cap_svc, exec_svc, _ = _setup(tmp_path)
    handlers = CapabilityHandlerRegistry()
    # Second bootstrap call must remain idempotent
    register_investigation_capabilities(sf, handlers)

    agent = agent_svc.get_agent(INVESTIGATION_AGENT_ID)
    assert agent.agent_id == INVESTIGATION_AGENT_ID

    caps = cap_svc.list_capabilities(only_enabled=True)
    registered_ids = {c.capability_id for c in caps}
    expected_ids = {s.capability_id for s in INVESTIGATION_CAPABILITY_SPECS}
    assert len(expected_ids) == 7
    assert expected_ids.issubset(registered_ids)
    assert Permission.ANALYZE_RISK in set(
        cap_svc.get_capability("risk_assessment", INVESTIGATION_CAPABILITY_VERSION).required_permissions
    )


def test_capability_execution_enforces_analyze_risk_permission(tmp_path: Path) -> None:
    _, _, _, exec_svc, sim_svc = _setup(tmp_path)
    sim_run = sim_svc.run_simulation(
        SimulationConfig(
            seed=42,
            num_creators=2,
            num_buyers=3,
            products_per_creator=2,
            num_transactions=6,
            start_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
            end_date=datetime(2026, 1, 15, tzinfo=timezone.utc),
        )
    )
    txns = sim_svc.list_transactions_for_run(sim_run.run_id)
    limited_principal = ExecutionPrincipal(
        principal_id="limited-1",
        principal_type="SYSTEM_ORCHESTRATOR",
        permissions=frozenset(
            {
                Permission.READ_TRANSACTION,
                Permission.READ_EVIDENCE,
                Permission.PROPOSE_DECISION,
            }
        ),
        issued_by="test-harness",
    )
    with pytest.raises(PermissionDeniedError):
        exec_svc.execute(
            CapabilityExecutionRequest(
                agent_id=INVESTIGATION_AGENT_ID,
                capability_id="risk_assessment",
                input_payload={"run_id": sim_run.run_id, "transaction_id": txns[0].transaction_id},
            ),
            principal=limited_principal,
        )


def test_deterministic_baseline_sampling_ordering_truncation_and_confidence_penalty(
    tmp_path: Path,
) -> None:
    sf, _, _, exec_svc, sim_svc = _setup(tmp_path)
    sim_run = sim_svc.run_simulation(
        SimulationConfig(
            seed=77,
            num_creators=3,
            num_buyers=4,
            products_per_creator=4,
            num_transactions=8,
            scenario_distribution={
                ScenarioType.SUSPICIOUS_UNUSUAL_AMOUNT: 2,
                ScenarioType.NORMAL_SINGLE_PURCHASE: 6,
            },
            start_date=datetime(2026, 2, 1, tzinfo=timezone.utc),
            end_date=datetime(2026, 2, 20, tzinfo=timezone.utc),
        )
    )

    txns = sim_svc.list_transactions_for_run(sim_run.run_id)
    outlier_txn = max(txns, key=lambda t: t.gross_amount)

    # Full baseline (query_limit larger than total comparable products)
    full_resp = exec_svc.execute(
        CapabilityExecutionRequest(
            agent_id=INVESTIGATION_AGENT_ID,
            capability_id="transaction_pattern_analysis",
            input_payload={
                "run_id": sim_run.run_id,
                "transaction_id": outlier_txn.transaction_id,
                "query_limit": 200,
            },
            idempotency_key="cap-full-baseline-1",
        ),
        principal=_full_investigation_principal(),
    )
    full_out = full_resp.output_payload or {}
    full_bs = full_out["baseline_sampling"]
    assert full_bs["baseline_truncated"] is False
    assert full_bs["baseline_coverage"] == BaselineCoverage.COMPLETE.value
    assert full_bs["baseline_ordering"] == "created_at ASC, product_id ASC"
    assert full_bs["confidence_penalty_applied"] == 0
    full_outlier_findings = [
        f for f in full_out["findings"] if f["finding_code"] == "AMOUNT_OUTLIER_DETECTED"
    ]
    assert len(full_outlier_findings) == 1
    assert full_outlier_findings[0]["confidence_score"] == 90

    # Add extra comparable products in the same category so query_limit=3 truncates deterministically
    session = sf()
    try:
        prod = session.get(SimProduct, outlier_txn.product_id)
        assert prod is not None
        for idx in range(6):
            session.add(
                SimProduct(
                    product_id=f"{sim_run.run_id}:extra-prod-{idx:02d}",
                    run_id=sim_run.run_id,
                    logical_id=f"extra-prod-{idx:02d}",
                    creator_id=prod.creator_id,
                    product_name=f"Extra Comparable {idx}",
                    category=prod.category,
                    price_minor_units=50_000 + idx * 1_000,
                    currency=prod.currency,
                    created_at=datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=idx),
                    status="ACTIVE",
                )
            )
        session.commit()

        trunc_a = analyze_transaction_pattern(
            session,
            run_id=sim_run.run_id,
            transaction_id=outlier_txn.transaction_id,
            query_limit=3,
        )
        trunc_b = analyze_transaction_pattern(
            session,
            run_id=sim_run.run_id,
            transaction_id=outlier_txn.transaction_id,
            query_limit=3,
        )
    finally:
        session.close()

    # Deterministic repeated execution under truncation yields identical sample & stats
    assert trunc_a.baseline_sampling == trunc_b.baseline_sampling
    assert trunc_a.baseline_median_minor_units == trunc_b.baseline_median_minor_units
    assert trunc_a.baseline_sampling.baseline_sample_size == 3
    assert trunc_a.baseline_sampling.baseline_total_comparable_count > 3
    assert trunc_a.baseline_sampling.baseline_truncated is True
    assert trunc_a.baseline_sampling.baseline_coverage == BaselineCoverage.INCOMPLETE
    assert trunc_a.baseline_sampling.confidence_penalty_applied > 0
    assert trunc_a.baseline_sampling.confidence_adjustment_reason == "INCOMPLETE_BASELINE_COVERAGE"

    trunc_outliers = [
        f for f in trunc_a.findings if f.finding_code == "AMOUNT_OUTLIER_DETECTED"
    ]
    assert len(trunc_outliers) == 1
    assert trunc_outliers[0].confidence_score < full_outlier_findings[0]["confidence_score"]
    assert "incomplete baseline coverage" in trunc_outliers[0].summary.lower()
    assert "does not represent the entire product population" in trunc_outliers[0].summary.lower()
